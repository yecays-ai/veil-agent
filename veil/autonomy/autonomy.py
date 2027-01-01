"""Service-local autonomy timer, wake controls, and durable activity log."""
import json
import random
import threading
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import groupby

from veil import prompts
from veil.autonomy import wake_context, wake_record
from veil.chat import followup_context
from veil.chat import tool_schemas as chat_tools
from veil.core.agent_types import (
    AUTONOMY_WAKE,
    GLANCE_WAKE,
    BudgetExceeded,
    EmptyReplyError,
    RequestFailed,
    RequestNotSent,
    TooLong,
    UserError,
    identity_text,
    now,
)
from veil.core.facts import (
    ACTIVITY_RESULTS,
    activity_deliveries,
    daily_activity_stats,
    tool_state,
)
from veil.core.model_settings import activity_paused
from veil.paths import atomic_write_bytes
from veil.tools import approvals
from veil.tools.tool_facts import interrupted_wake_tools, lab_files_changed

MAX_CONTEXT_BYTES = 32 * 1024
MAX_ALARM_REASON_CHARS = 300
ALARM_CONTEXT_BYTES = MAX_CONTEXT_BYTES // 8
ALARM_STATES = {'pending', 'claimed', 'consumed', 'missed', 'cancelled'}
ALARM_HISTORY_LIMIT = 10
RHYTHM_MODES = ('normal', 'silent', 'custom')
MIN_NATURAL_GAP = 20


class BackgroundRunState:
    """Own background scheduler busy and interrupt state; Hub only projects snapshots and forwards user requests."""

    def __init__(self, *, on_change=None):
        self._lock = threading.Lock()
        self._depth = 0
        self._claimed = False
        self.interrupted = threading.Event()
        self._on_change = on_change

    @property
    def busy(self):
        with self._lock:
            return self._depth > 0 or self._claimed

    def claim_due(self, inputs, glance, autonomy, activity, *, stopping, on_claim):
        # Probe outside the input lock. A user message may arrive during due().
        for controller, wake in ((glance, GLANCE_WAKE), (autonomy, AUTONOMY_WAKE)):
            if controller is None:
                continue
            periodic = wake is AUTONOMY_WAKE
            composing = inputs.is_composing()
            if composing or not controller.due():
                continue
            with inputs.cond:
                if stopping() or not inputs.is_empty() or inputs.submission_pending:
                    return None
                composing = inputs.is_composing()
                claimed = not composing and (not periodic or activity.enabled()) and controller.claim_due()
                if claimed:
                    self.claim_wake()
                    on_claim()
                    return wake
        return None

    def claim_wake(self):
        with self._lock:
            self._claimed = True
            self.interrupted.clear()
        if self._on_change:
            self._on_change()

    def reset_claim(self):
        with self._lock:
            self._claimed = False
            if self._depth == 0:
                self.interrupted.clear()
        if self._on_change:
            self._on_change()

    def begin(self):
        with self._lock:
            self._depth += 1
            self._claimed = False
        if self._on_change:
            self._on_change()

    def end(self):
        with self._lock:
            self._depth = max(0, self._depth - 1)
            if self._depth == 0:
                self._claimed = False
                self.interrupted.clear()
        if self._on_change:
            self._on_change()

    @contextmanager
    def scope(self):
        self.begin()
        try:
            yield self
        finally:
            self.end()

    def request_interrupt(self):
        self.interrupted.set()
        if self._on_change:
            self._on_change()

    def should_yield(self, *, stopping=False, enabled=True):
        return bool(stopping or self.interrupted.is_set() or not enabled)


def _load_json(path, default, error_msg):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default
    except (OSError, ValueError, UnicodeError) as exc:
        raise UserError(error_msg) from exc


class AutonomyController:
    @property
    def daily_max_runs(self):
        return self.activity.wake_limit(self.chat.cfg, self._today())

    @property
    def daily_budget(self):
        return self.chat.budget.autonomy_daily

    def __init__(self, chat, hub):
        self.chat, self.hub, self.activity = chat, hub, hub.activity
        chat.autonomy_controller = self
        self.activity.bind(chat)
        chat.budget.autonomy_daily = chat.cfg.autonomy['daily_budget_cny']
        root = chat.store.root / chat.cfg.id
        self.path = f'{chat.cfg.id}/autonomy.jsonl'
        self.active_path, self.alarm_path = root / 'autonomy-active.json', root / 'autonomy-alarm.json'
        self.rhythm_path, self.quiet_path = root / 'autonomy-rhythm.json', root / 'autonomy-quiet.json'
        self.interval = timedelta(minutes=chat.cfg.autonomy['interval_minutes'])
        self.min_alarm_gap = timedelta(minutes=chat.cfg.autonomy.get('min_alarm_gap_minutes', 15))
        self.quiet_hours = chat.cfg.autonomy.get('quiet_hours')
        self.quiet_default = chat.cfg.autonomy.get('quiet_hours_enabled', self.quiet_hours is not None)
        self.started_at = datetime.fromisoformat(now())
        self.rows = chat.store.read(self.path)
        self.claimed_alarm_ids = set()
        self._read_alarms(restart=True)
        self._recover_active()
        self._validate_rows()
        self._read_rhythm()
        self.active, self.claimed_wake_reason, self.missed_shown = False, None, set()
        self.garden_wake_pending = set()

    def _validate_rows(self):
        str_fields = ('started_at', 'finished_at', 'decision', 'reason', 'result_reason', 'current_focus', 'next_step')
        required = (*str_fields, 'tools', 'lab_files_changed', 'result', 'cost_cny')
        for row in self.rows:
            try:
                if (not isinstance(row, dict) or any(k not in row for k in required)
                        or row['result'] not in ACTIVITY_RESULTS
                        or not isinstance(row['tools'], list)
                        or not all(isinstance(i, dict) and all(isinstance(i.get(k), str) for k in ('tool', 'path', 'state')) for i in row['tools'])
                        or not isinstance(row['lab_files_changed'], list) or not all(isinstance(i, str) for i in row['lab_files_changed'])
                        or not all(isinstance(row[k], str) for k in str_fields)):
                    raise ValueError('invalid record')
                datetime.fromisoformat(row['started_at'])
                datetime.fromisoformat(row['finished_at'])
                amount = Decimal(row['cost_cny'])
                if not amount.is_finite() or amount < 0:
                    raise ValueError('invalid cost')
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                raise UserError('自主活动记录不完整，已停止；请保留 data 文件夹。') from exc

    @staticmethod
    def _valid_alarm(alarm):
        if (not isinstance(alarm, dict) or not isinstance(alarm.get('alarm_id'), str) or not alarm['alarm_id']
                or alarm.get('state') not in ALARM_STATES or not isinstance(alarm.get('at'), str)
                or not isinstance(alarm.get('reason'), str) or len(alarm['reason']) > MAX_ALARM_REASON_CHARS):
            raise UserError('Scheduled wake state is incomplete. Keep the data folder intact.')
        cleaned = {k: v for k, v in alarm.items() if k != 'time'}
        if alarm['state'] == 'cancelled':
            return cleaned
        try:
            datetime.fromisoformat(alarm['at']).astimezone()
        except (ValueError, OverflowError, OSError) as exc:
            raise UserError('Scheduled wake time is invalid. Keep the data folder intact.') from exc
        if alarm['state'] == 'pending' and not alarm['reason'].strip():
            raise UserError('Scheduled wake reason is missing. Keep the data folder intact.')
        return cleaned

    def _load_alarms(self):
        data = _load_json(self.alarm_path, None, 'Scheduled wake state could not be read safely. Keep the data folder intact.')
        if data is None:
            return []
        data = data.get('alarms', [data]) if isinstance(data, dict) else [data]
        if not isinstance(data, list):
            raise UserError('Scheduled wake state is incomplete. Keep the data folder intact.')
        return [self._valid_alarm(a) for a in data]

    def _read_alarms(self, *, restart=False):
        alarms = self._load_alarms()
        claimed = [a for a in alarms if a['state'] == 'claimed' and a['alarm_id'] not in self.claimed_alarm_ids]
        if claimed:
            tasks = self.chat.paused_tasks.alarm_tasks()
            lost = [a for a in claimed if a['alarm_id'] not in tasks]
            reason = 'wake recovery ended before model input'
            if restart:
                reason = 'delivery unconfirmed after interruption' if self.active_path.exists() else 'wake stopped before model dispatch'
            for alarm in lost:
                alarm.update(state='missed', missed_reason=reason)
            if lost:
                self._save_alarms(alarms)
        return alarms

    def _save_alarms(self, alarms):
        keep, done = [], []
        for alarm in alarms:
            unreported = alarm['state'] == 'missed' and not alarm.get('missed_reported')
            if alarm['state'] in ('pending', 'claimed') or unreported:
                keep.append(alarm)
            else:
                done.append(alarm)
        self.chat.store.replace(f'{self.chat.cfg.id}/autonomy-alarm.json', {'alarms': done[-ALARM_HISTORY_LIMIT:] + keep})

    def _pending_alarms(self, *, recovering=False):
        alarms = (a for a in self._read_alarms() if a['state'] == 'pending' or
                  recovering and a['state'] == 'claimed' and a['alarm_id'] not in self.claimed_alarm_ids)
        return sorted(alarms, key=lambda a: self._local_time(a['at']))

    @staticmethod
    def _local_time(value):
        return datetime.fromisoformat(value).astimezone()

    @staticmethod
    def _alarm_note(alarm):
        return alarm['reason'] + (' ' + alarm['ref'] if alarm.get('ref') else '')

    @staticmethod
    def _alarm_note_bytes(note):
        return len(json.dumps(note, ensure_ascii=False).encode()) + 2

    def _alarm_batches(self, alarms):
        # The original notes and references must fit in one wake; coalesce what fits.
        batch, remaining = [], ALARM_CONTEXT_BYTES
        for alarm in alarms:
            size = self._alarm_note_bytes(self._alarm_note(alarm))
            if batch and size > remaining:
                yield batch
                batch, remaining = [], ALARM_CONTEXT_BYTES
            batch.append(alarm)
            remaining -= size
        if batch:
            yield batch

    def _alarm_schedule(self, current):
        quiet = self.quiet_enabled()
        days = {}
        for at, alarms in groupby(self._pending_alarms(), key=lambda a: max(current, self._local_time(a['at']))):
            eligible = [a for a in alarms if not quiet or not self._quiet_bounds(self._local_time(a['at']))]
            if eligible:
                days.setdefault(self._today(at), []).extend(at for _ in self._alarm_batches(eligible))
        return days

    def alarm_notes(self, batch):
        notes = [self._alarm_note(a) for a in batch]
        spare = ALARM_CONTEXT_BYTES - sum(map(self._alarm_note_bytes, notes))
        for index, alarm in enumerate(batch):
            if alarm.get('ref'):
                detail = followup_context.describe_followup(self.chat, alarm)
                extra = self._alarm_note_bytes(detail) - self._alarm_note_bytes(notes[index])
                if extra <= spare:
                    notes[index] = detail
                    spare -= extra
        return notes[0] if len(notes) == 1 else notes

    def _transition_alarms(self, ids, state, reason=None):
        try:
            alarms = self._load_alarms()
            for alarm in alarms:
                if alarm['alarm_id'] in ids and alarm['state'] != 'cancelled':
                    alarm['state'] = state
                    if reason:
                        alarm['missed_reason'] = reason
            self._save_alarms(alarms)
        except OSError as exc:
            raise UserError('Scheduled wake state could not be updated safely; no wake was started. Keep the data folder intact.') from exc

    def set_my_alarm(self, args):
        if not isinstance(args, dict):
            return 'The scheduled wake was not changed because the arguments are invalid.', '被拒绝', 'set_my_alarm'
        at, reason, cancel = args.get('at'), args.get('reason', ''), args.get('cancel', '')
        if not isinstance(at, str) or not isinstance(cancel, str):
            return 'The at value must be a local ISO timestamp, or an empty string to cancel.', '被拒绝', 'set_my_alarm'
        if not at.strip():
            target = cancel.strip()
            if not target:
                return 'To cancel a scheduled wake, give its ID or use cancel: all.', '被拒绝', 'set_my_alarm'
            alarms = self._pending_alarms(recovering=True)
            chosen = {a['alarm_id'] for a in alarms if target == 'all' or a['alarm_id'] == target}
            if not chosen:
                return 'There is no matching scheduled wake to cancel.', '成功', 'no scheduled wake'
            try:
                self._transition_alarms(chosen, 'cancelled')
                if any(a['state'] == 'claimed' and a['alarm_id'] in chosen for a in alarms):
                    tasks = self.chat.paused_tasks
                    links = tasks.alarm_tasks()
                    remaining = {a['alarm_id'] for a in alarms} - chosen
                    retained = {task for key, task in links.items() if key in remaining}
                    for task_id in {task for key, task in links.items() if key in chosen} - retained:
                        tasks.cancel_paused_task('alarm_cancelled', task_id=task_id)
            except (UserError, OSError):
                return 'Cancellation could not be confirmed. Check my_log(view=alarms).', '出错', 'cancel scheduled wake'
            return f'Cancelled {len(chosen)} scheduled wake(s).', '成功', 'cancel scheduled wake'
        if not self.activity.enabled():
            return 'Autonomous activity is paused. Resume it before scheduling a wake.', '被拒绝', 'set_my_alarm'
        if not isinstance(reason, str):
            return 'The reason must be one short sentence.', '被拒绝', 'set_my_alarm'
        ref = args.get('ref', '')
        if not followup_context.valid_ref(ref):
            return 'Use a valid follow-up ref.', '被拒绝', 'set_my_alarm'
        reason = ' '.join(reason.split())
        if not reason or len(reason) > MAX_ALARM_REASON_CHARS:
            return f'The reason must contain 1 to {MAX_ALARM_REASON_CHARS} characters.', '被拒绝', 'set_my_alarm'
        try:
            scheduled = datetime.fromisoformat(at.strip()).astimezone()
        except (ValueError, OverflowError, OSError):
            return 'The at value must be a valid local ISO timestamp.', '被拒绝', 'set_my_alarm'
        current = datetime.now().astimezone()
        if scheduled < (earliest := current + self.min_alarm_gap):
            return f'The wake time cannot be earlier than {earliest.isoformat()}. No alarm was saved.', '被拒绝', 'set_my_alarm'
        if self.in_quiet(scheduled):
            return (identity_text(f'{scheduled.isoformat()} is inside the night quiet hours ({self.quiet_text()}) {{user_name}} set; '
                                  'no autonomous wake happens then. Choose a time outside them.', getattr(self.chat, 'cfg', None)), '被拒绝', 'set_my_alarm')
        try:
            alarms = self._read_alarms()
            alarm = {'alarm_id': uuid.uuid4().hex[:8], 'at': scheduled.isoformat(), 'reason': reason, 'state': 'pending', 'set_at': current.isoformat()}
            if ref:
                alarm['ref'] = ref
            self._save_alarms(alarms + [alarm])
        except OSError:
            return 'The scheduled wake could not be saved safely; the previous state was preserved.', '出错', 'set_my_alarm'
        day = self._today(scheduled)
        used, limit = self._eligible_count(day), self.activity.wake_limit(self.chat.cfg, day)
        reserved = len(self._alarm_schedule(current).get(day, ()))
        remaining = max(limit - used, 0)
        note = (f' All {limit} wakes for that day are already used, so it will not happen unless more slots become available.'
                if not remaining else
                f' That day has {remaining} of {limit} wakes left, with {min(reserved, remaining)} '
                'reserved for scheduled wakes before natural wakes.')
        if reserved > remaining > 0:
            note += ' There are more scheduled wake slots than remaining; earlier alarms have priority.'
        return (f'Wake {alarm["alarm_id"]} is scheduled for {scheduled.isoformat()}. Your note: {reason}{note}'
                ' It rings even if your natural rhythm is set to quiet or off.', '成功', f'{scheduled.isoformat()} | {reason}')

    def _read_rhythm(self):
        data = _load_json(self.rhythm_path, None, 'Wake rhythm setting could not be read safely. Keep the data folder intact.')
        if data is None:
            return {'mode': 'normal'}
        try:
            mode = data['mode']
            if mode == 'quieter':  # Read existing temporary settings as an equivalent interval.
                mode = data['mode'] = 'custom'
                data['interval_minutes'] = max(1, round(self.interval.total_seconds() / 60 * 2.5))
            until = datetime.fromisoformat(data['until'])
            if until.tzinfo is None:
                until = until.astimezone()
            set_at = datetime.fromisoformat(data['set_at']).astimezone()
            if mode not in RHYTHM_MODES or mode == 'normal' or not isinstance(data.get('reason'), str):
                raise ValueError(mode)
            if mode == 'custom' and (type(data['interval_minutes']) is not int or data['interval_minutes'] < 1):
                raise ValueError(data['interval_minutes'])
        except (KeyError, TypeError, ValueError) as exc:
            raise UserError('Wake rhythm setting is invalid. Keep the data folder intact.') from exc
        if datetime.now().astimezone() >= until:
            return {'mode': 'normal', 'since': until}
        return {**{k: v for k, v in data.items() if k != 'time'}, 'until': until, 'set_at': set_at, 'since': set_at}

    def adjust_my_clock(self, args):
        if not isinstance(args, dict) or args.get('mode') not in RHYTHM_MODES:
            return 'mode must be one of: ' + ', '.join(RHYTHM_MODES) + '.', '被拒绝', 'adjust_my_clock'
        mode, current = args['mode'], datetime.now().astimezone()
        if mode == 'normal':
            rhythm = self._read_rhythm()
            if rhythm['mode'] == 'normal':
                return 'Your natural wake rhythm is already normal.', '成功', 'rhythm normal'
            # End the actual active setting, keeping the existing on-disk format readable by older builds.
            record = {k: v for k, v in rhythm.items() if k not in ('since', 'until', 'set_at')}
            record.update(until=current.isoformat(), set_at=rhythm['set_at'].isoformat())
            try:
                self.chat.store.replace(f'{self.chat.cfg.id}/autonomy-rhythm.json', record)
            except OSError:
                return 'The rhythm could not be changed safely; the previous setting stays.', '出错', 'adjust_my_clock'
            return 'Your natural wake rhythm is back to normal now.', '成功', 'rhythm normal'
        minutes, reason = args.get('minutes'), args.get('reason', '')
        if type(minutes) is not int or minutes < 1:
            return 'Use a positive whole number of minutes.', '被拒绝', 'adjust_my_clock'
        if not isinstance(reason, str) or not ' '.join(reason.split()) or len(reason) > MAX_ALARM_REASON_CHARS:
            return f'The reason must contain 1 to {MAX_ALARM_REASON_CHARS} characters.', '被拒绝', 'adjust_my_clock'
        try:
            until = current + timedelta(minutes=minutes)
        except OverflowError:
            return 'Choose a duration within the calendar range.', '被拒绝', 'adjust_my_clock'
        record = {'mode': mode, 'until': until.isoformat(), 'set_at': current.isoformat(), 'reason': ' '.join(reason.split())}
        if mode == 'custom':
            interval = args.get('interval_minutes')
            if type(interval) is not int or interval < 1:
                return 'Choose a positive interval in whole minutes.', '被拒绝', 'adjust_my_clock'
            try:
                current + timedelta(minutes=interval)
            except OverflowError:
                return 'Choose an interval within the calendar range.', '被拒绝', 'adjust_my_clock'
            record['interval_minutes'] = interval
        try:
            self.chat.store.replace(f'{self.chat.cfg.id}/autonomy-rhythm.json', record)
        except OSError:
            return 'The rhythm could not be changed safely; the previous setting stays.', '出错', 'adjust_my_clock'
        return (identity_text(f'Natural wake rhythm set: {self.rhythm_text()} Scheduled wakes you set still ring. '
                              "{user_name}'s daily limit and quiet hours still apply.", getattr(self.chat, 'cfg', None)), '成功', f'rhythm {mode} {minutes}min')

    def _mean_interval(self, rhythm):
        base = self.interval.total_seconds() / 60
        return {'silent': None, 'custom': float(rhythm.get('interval_minutes', base))}.get(rhythm['mode'], base)

    def rhythm_text(self):
        rhythm = self._read_rhythm()
        if rhythm['mode'] == 'normal':
            return f'normal (natural wakes about every {round(self._mean_interval(rhythm))} minutes on average).'
        left = max(int((rhythm['until'] - datetime.now().astimezone()).total_seconds() // 60), 0)
        mode = rhythm['mode']
        if mode == 'silent':
            what = 'no natural wakes'
        else:
            what = f'custom, about every {rhythm["interval_minutes"]} minutes'
        return f'{what} until {rhythm["until"].strftime("%H:%M")} ({left} min left), then normal again. You set it because: {json.dumps(rhythm["reason"], ensure_ascii=False)}.'

    def _natural_wait(self, reference, mean):
        rng = random.Random(f'{reference.isoformat()}|{mean:.1f}')
        return max(min(rng.gammavariate(3, 1 / 3) * mean, 3 * mean), min(MIN_NATURAL_GAP, mean / 3))

    def _periodic_next_wake(self, state):
        try:
            reference = max(datetime.fromisoformat(state['enabled_at']), self.started_at) if state['enabled_at'] else self.started_at
        except (TypeError, ValueError) as exc:
            raise UserError('自主活动开关状态损坏，已停止；请保留 data 文件夹。') from exc
        for row in reversed(self.rows):
            if row.get('wake_source') == 'garden':
                continue
            try:
                when = datetime.fromisoformat(row['started_at'])
            except (TypeError, ValueError) as exc:
                raise UserError('自主活动记录时间损坏，已停止；请保留 data 文件夹。') from exc
            if when >= reference:
                reference = max(reference, when)
                break
        rhythm = self._read_rhythm()
        if rhythm.get('since'):
            reference = max(reference, rhythm['since'])
        if (mean := self._mean_interval(rhythm)) is None:
            return None
        wait = timedelta(minutes=self._natural_wait(reference, mean))
        if rhythm['mode'] != 'normal' and wait >= rhythm['until'] - reference:
            reference = rhythm['until']
            wait = timedelta(minutes=self._natural_wait(reference, self._mean_interval({'mode': 'normal'})))
        try:
            return reference + wait
        except OverflowError:
            # No representable natural wake. Explicit alarms still participate in next_wake.
            return None

    def next_wake(self):
        state = self.activity.snapshot()
        if not state['enabled'] or activity_paused(self.chat.cfg, 'autonomy'):
            return None
        current = datetime.now().astimezone()
        periodic = self._periodic_next_wake(state)
        days = self._alarm_schedule(current)
        if periodic is not None:
            if self.quiet_enabled() and (bounds := self._quiet_bounds(max(current, periodic))):
                periodic = bounds[1]
            days.setdefault(self._today(max(current, periodic)), [])
            if periodic.date() <= current.date():
                days.setdefault(self._today(current + timedelta(days=1)), [])
        for day in sorted(days):
            remaining = self.activity.wake_limit(self.chat.cfg, day) - self._eligible_count(day)
            if remaining <= 0:
                continue
            alarms = days[day]
            if periodic is not None and self._today(periodic) <= day and len(alarms) < remaining:
                # A spent day's natural wake becomes eligible again at the next local midnight.
                if day > self._today(current) and self._today(periodic) < day:
                    periodic = datetime.fromisoformat(day).astimezone()
                    if self.quiet_enabled() and (bounds := self._quiet_bounds(periodic)):
                        periodic = bounds[1]
                return min(periodic, alarms[0]) if alarms else periodic
            if alarms:
                return alarms[0]
        return None

    def _recover_active(self):
        try:
            active = json.loads(self.active_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return
        except (ValueError, UnicodeError) as exc:
            raise UserError('自主活动中断标记损坏，已停止；请保留 data 文件夹。') from exc
        if not isinstance(active, dict) or not isinstance(active.get('started_at'), str):
            raise UserError('自主活动中断标记不完整，已停止；请保留 data 文件夹。')
        try:
            datetime.fromisoformat(active['started_at'])
        except ValueError as exc:
            raise UserError('自主活动中断标记时间损坏，已停止；请保留 data 文件夹。') from exc
        wake_id = active['started_at']
        if any(r.get('started_at') == wake_id for r in self.rows):
            self.active_path.unlink(missing_ok=True)
            return
        budget, character = self.chat.budget, self.chat.cfg.id
        pending = getattr(self.chat, 'pending_approvals', None)
        cost = budget.wake_cost(character, wake_id)
        # A paid dispatch can settle at zero and still consume its grant.
        if (pending is not None
                and not cost
                and not budget.wake_paid_dispatched(character, wake_id)):
            pending.release_unsent_budget_grant(wake_id)
        tools = interrupted_wake_tools(self.chat.store.read_incremental(f'{character}/tools.jsonl'), wake_id)
        self._append({
            'started_at': wake_id, 'finished_at': now(), 'note': '',
            **({'wake_source': 'garden'} if active.get('wake_source') == 'garden' else {}), 'decision': '服务异常停止，本次不会自动重试。', 'reason': '',
            'tools': tools, 'lab_files_changed': lab_files_changed(tools),
            'result': '被打断',
            'result_reason': '后台任务中断。', 'current_focus': '',
            'next_step': '',
            'cost_cny': str(cost),
        })
        self.active_path.unlink(missing_ok=True)

    def quiet_enabled(self):
        if not self.quiet_hours:
            return False
        state = _load_json(self.quiet_path, None, 'Quiet-hours setting could not be read safely. Keep the data folder intact.')
        if state is None:
            return bool(self.quiet_default)
        if not isinstance(state, dict) or type(state.get('enabled')) is not bool:
            raise UserError('Quiet-hours setting is invalid. Keep the data folder intact.')
        return state['enabled']

    def set_quiet_enabled(self, enabled):
        if not self.quiet_hours:
            return False
        previous = self.quiet_enabled()
        self.chat.store.replace(f'{self.chat.cfg.id}/autonomy-quiet.json', {'enabled': bool(enabled)})
        if previous != enabled and self.chat is not None:
            try:
                chat_tools.record_capability_change(
                    self.chat, identity_text(f'{{user_name}} turned night quiet hours ({self.quiet_text()}) {"on" if enabled else "off"}: ', getattr(self.chat, 'cfg', None))
                    + ('no autonomous wakes happen during them.' if enabled else 'autonomous wakes may happen at night again.'),
                    failure_context='未切换夜间安静时段')
            except Exception:
                self.chat.store.replace(f'{self.chat.cfg.id}/autonomy-quiet.json', {'enabled': previous})
                raise
        return True

    def quiet_text(self):
        if not self.quiet_hours:
            return ''
        (sh, sm), (eh, em) = self.quiet_hours
        return f'{sh:02d}:{sm:02d}-{eh:02d}:{em:02d}'

    def _quiet_bounds(self, stamp):
        (sh, sm), (eh, em) = self.quiet_hours
        for offset in (0, -1):
            day = stamp + timedelta(days=offset)
            start = day.replace(hour=sh, minute=sm, second=0, microsecond=0)
            end = day.replace(hour=eh, minute=em, second=0, microsecond=0)
            if end <= start:
                if day.date() == datetime.max.date():
                    end = datetime.max.replace(tzinfo=day.tzinfo)
                else:
                    end += timedelta(days=1)
            if start <= stamp < end:
                return start, end
        return None

    def in_quiet(self, stamp=None):
        return bool(self.quiet_enabled() and self._quiet_bounds(stamp or datetime.now().astimezone()))

    def can_deliver_care(self, stamp):
        from veil.interaction import relationship_state

        return (self.activity.enabled() and not self.in_quiet(stamp)
                and not activity_paused(self.chat.cfg, 'autonomy')
                and not relationship_state(self.chat)['user']['blocked'])

    def wake_count_text(self, day=None):
        day = day or self._today()
        parts = [prompts.fill(prompts.text('autonomy.wake_count'), {'used': self._eligible_count(day), 'max': self.activity.wake_limit(self.chat.cfg, day)})]
        if self.quiet_enabled():
            parts.append(prompts.fill(prompts.text('autonomy.wake_quiet'), {'hours': self.quiet_text()}))
        parts.append(prompts.fill(prompts.text('autonomy.wake_rhythm'), {'rhythm': self.rhythm_text()}))
        if pending := self._pending_alarms():
            shown = []
            remaining = ALARM_CONTEXT_BYTES
            for alarm in pending:
                when = self._local_time(alarm['at']).strftime('%Y-%m-%d %H:%M')
                line = f'{alarm["alarm_id"]} at {when} {json.dumps(alarm["reason"], ensure_ascii=False)}'
                if alarm.get('ref'):
                    line += ' ' + json.dumps(alarm['ref'], ensure_ascii=False)
                remaining -= len(line.encode()) + 2
                if remaining < 0:
                    shown.append(f'{len(pending)} pending in total. See my_log(view=alarms).')
                    break
                shown.append(line)
            parts.append(prompts.fill(prompts.text('autonomy.wake_scheduled'), {'alarms': '; '.join(shown)}))
        return ' '.join(parts)

    def _today(self, stamp=None):
        return stamp.date().isoformat() if stamp else self.chat.budget.clock()[:10]

    def _eligible_count(self, day=None):
        day = day or self._today()
        used = self.activity.wake_count(self.rows, day)
        # A fresh wake occupies its slot before its final receipt is appended. Resumes already have a row.
        bg = self.chat.bg
        if self.active and bg and not bg.is_glance and bg.wake_source != 'garden' and bg.run_id.startswith(day):
            used += 1
        return used

    def _wake_blocked(self, current, due_alarms, *, garden=False):
        limit = self.daily_max_runs
        if self._eligible_count() >= limit:
            if due_alarms:
                self._transition_alarms({a['alarm_id'] for a in due_alarms}, 'missed', 'daily wake limit reached')
                due_alarms.clear()
            if not garden or limit <= 0:
                return True
        if self.in_quiet(current):
            if due_alarms:
                self._transition_alarms({a['alarm_id'] for a in due_alarms}, 'missed', 'night quiet hours')
            return True
        if quiet_ids := {a['alarm_id'] for a in due_alarms if self.in_quiet(self._local_time(a['at']))}:
            self._transition_alarms(quiet_ids, 'missed', 'night quiet hours')
            due_alarms[:] = [a for a in due_alarms if a['alarm_id'] not in quiet_ids]
        return False

    def garden_wake_enabled(self):
        return (self.chat.cfg.autonomy.get('garden_wake_enabled') is True and self.daily_max_runs > 0
                and self.chat.mcp_services.available_for_chat('galatea_garden'))

    def wake_allowed(self):
        return self.activity.enabled() and not activity_paused(self.chat.cfg, 'autonomy') and not self.in_quiet()

    def queue_garden_wake(self, reason):
        if not self.wake_allowed() or not self.garden_wake_enabled() or wake_context.routes_cooling(self.chat):
            return None
        coalesced = bool(self.garden_wake_pending)
        self.garden_wake_pending.add(reason)
        return coalesced

    def due(self, *, allow_periodic=True):
        return self._scheduled_wake(allow_periodic, claim=False)

    def claim_due(self, *, allow_periodic=True):
        return self._scheduled_wake(allow_periodic, claim=True)

    def _scheduled_wake(self, allow_periodic, *, claim):
        if not self.activity.enabled() or activity_paused(self.chat.cfg, 'autonomy'):
            self.garden_wake_pending.clear()
            return False
        current = datetime.now().astimezone()
        alarms = [a for a in self._pending_alarms() if self._local_time(a['at']) <= current]
        if self.garden_wake_pending and not self.garden_wake_enabled():
            self.garden_wake_pending.clear()
        if self._wake_blocked(current, alarms, garden=self.garden_wake_pending):
            self.garden_wake_pending.clear()
            return False
        if wake_context.routes_cooling(self.chat):
            return False
        if alarms:
            if claim:
                batch = next(self._alarm_batches(alarms))
                ids = {a['alarm_id'] for a in batch}
                notes = self.alarm_notes(batch)
                self._transition_alarms(ids, 'claimed')
                self.claimed_alarm_ids = ids
                self.claimed_wake_reason = notes
            return True
        next_at = self.next_wake() if allow_periodic else None
        # If both are due, alternate using the last completed activity, not a new counter.
        if next_at is not None and current >= next_at and (
                not self.garden_wake_pending or not self.rows or self.rows[-1].get('wake_source') == 'garden'):
            if claim:
                self.claimed_alarm_ids.clear()
                self.claimed_wake_reason = None
            return True
        if self.garden_wake_pending:
            if claim:
                self.claimed_alarm_ids.clear()
                self.claimed_wake_reason = {'source': 'garden', 'reasons': sorted(self.garden_wake_pending),
                                            'uses_ordinary_wake_slot': False, 'cost_budget': 'shared_daily'}
                self.garden_wake_pending.clear()
            return True
        return False

    def status(self):
        next_at = self.next_wake()
        return {
            'next_wake_at': max(next_at, datetime.now().astimezone()).isoformat() if next_at else None,
            'activity_history': _activity_history(self.chat, self.rows[-20:]),
            'activity_stats': daily_activity_stats(self.rows),
            'autonomy_busy': self.active, 'wakes_today': self._eligible_count(), 'daily_max_runs': self.daily_max_runs,
            'quiet_hours': self.quiet_text() or None, 'quiet_enabled': self.quiet_enabled(),
        }

    def _capture_approval(self, prompt):
        bg = getattr(self.chat, 'bg', None)
        return approvals.capture_deferred_action(getattr(self.chat, 'pending_approvals', None), prompt, bg.run_id if bg else None)

    def _context(self, wake_reason=None):
        return wake_context.build_wake_context(
            self, stamp=datetime.now().astimezone(), wake_reason=wake_reason,
            max_context_bytes=MAX_CONTEXT_BYTES)

    def wake_turn(self, run_id, suspended, **kwargs):
        return self.chat.background_turn(
            run_id, background_state=self._background_state(),
            message_lock=getattr(self.hub, 'cond', None),
            composing_active=getattr(self.hub, 'is_user_composing', None),
            should_yield=lambda: self.should_yield() or suspended(),
            approval=self._capture_approval, **kwargs,
        )

    def send_wake(self, *, alarm_ids=None, **send):
        self.claimed_alarm_ids = set(alarm_ids or ())
        try:
            context = self._context(self.chat.bg.wake_reason)
            return self.chat.send(context.text, autonomy=True, memory_query=context.memory_query, **send)
        finally:
            self.claimed_alarm_ids = set()
            if self.chat.bg.turn and self.chat.bg.turn.model_received_input:
                if alarm_ids:
                    self._transition_alarms(alarm_ids, 'consumed')
                self._mark_missed_reported()

    def _missed_alarm_text(self):
        try:
            alarms = self._read_alarms()
        except UserError:
            return ''
        self.missed_shown = set()
        lines = []
        remaining = ALARM_CONTEXT_BYTES
        for alarm in alarms:
            if alarm['state'] != 'missed' or alarm.get('missed_reported'):
                continue
            reason = alarm.get('missed_reason') or 'daily wake limit reached'
            line = (f'Scheduled wake report for {alarm["at"]}: {reason}. '
                    f'Your note was: {json.dumps(alarm["reason"], ensure_ascii=False)}\n')
            remaining -= len(line.encode())
            if remaining < 0:
                break
            self.missed_shown.add(alarm['alarm_id'])
            lines.append(line)
        return ''.join(lines)

    def _mark_missed_reported(self):
        shown, self.missed_shown = self.missed_shown, set()
        if not shown:
            return
        try:
            alarms = self._read_alarms()
            for a in alarms:
                if a['alarm_id'] in shown:
                    a['missed_reported'] = True
            self._save_alarms(alarms)
        except (OSError, UserError):
            pass

    def _background_state(self):
        return getattr(self.hub, 'background_state', None)

    def should_yield(self):
        state = self._background_state()
        if state is not None:
            return state.should_yield(stopping=self.hub.stopped, enabled=self.activity.enabled())
        return self.hub.stopped or self.hub.autonomy_interrupted.is_set() or not self.activity.enabled()

    def run(self):
        wake_reason, self.claimed_wake_reason = self.claimed_wake_reason, None
        garden = isinstance(wake_reason, dict) and wake_reason.get('source') == 'garden'
        ids = self.claimed_alarm_ids
        if not self.wake_allowed() or (garden and not self.garden_wake_enabled()):
            try:
                if ids:
                    self._transition_alarms(ids, 'pending')
                    self.claimed_alarm_ids.clear()
            finally:
                if state := self._background_state():
                    state.reset_claim()
            return
        started_at, self.active = now(), True
        record = {'started_at': started_at, 'finished_at': None, 'note': '', 'decision': '', 'reason': '', 'tools': [],
                  'lab_files_changed': [], 'result': '失败', 'result_reason': '', 'current_focus': '', 'next_step': '', 'cost_cny': '0'}
        if garden:
            record['wake_source'] = 'garden'
        delivery, grant, bg = ExitStack(), Decimal(0), None
        interrupted, budget_exhausted, answer = False, False, None
        try:
            tasks = self.chat.long_tasks
            suspended = tasks.pause_guard(self.chat, {} if garden else tasks.read_all())

            bg = delivery.enter_context(self.wake_turn(started_at, suspended))
            bg.wake_reason = wake_reason
            active = {'started_at': started_at}
            if garden:
                active['wake_source'] = 'garden'
            atomic_write_bytes(self.active_path, (json.dumps(active) + '\n').encode('utf-8'))
            pending_approvals = getattr(self.chat, 'pending_approvals', None)
            if pending_approvals is not None and not self.should_yield():
                grant = pending_approvals.take_next_budget_grant(self.should_yield, wake_id=started_at)
            if grant:
                delivery.enter_context(self.chat.budget.granted(grant))
            limits = self.activity.wake_budget(self.chat.cfg, self.chat.budget)
            run_budget = limits['remaining_cny' if garden else 'next_run_budget_cny'] + grant
            bg.run_budget = run_budget
            record['allocated_cny'] = str(run_budget)
            interrupted = bg.should_yield()
            if interrupted:
                answer = ''
            else:
                answer = self.send_wake(alarm_ids=ids)
        except BudgetExceeded as exc:
            budget_exhausted = True
            record.update(result='搁置', result_reason=str(exc), decision='后台预算不足，本次没有继续调用。')
            if not grant and not self.should_yield() and not self.chat.budget.wake_cost(self.chat.cfg.id, started_at):
                if problem := approvals.request_autonomy_budget_shortfall(self):
                    record['result_reason'] += ' ' + problem
        except (EmptyReplyError, RequestFailed, RequestNotSent, TooLong) as exc:
            record.update(result='失败', result_reason=str(exc), decision='本次自主请求未完成。')
        except UserError as exc:
            record.update(result='失败', result_reason=str(exc))
            raise
        finally:
            try:
                self._finish_wake(record, bg, answer, interrupted=interrupted, budget_exhausted=budget_exhausted)
                if grant and not self.chat.budget.wake_paid_dispatched(self.chat.cfg.id, started_at):
                    pending_approvals.release_unsent_budget_grant(started_at)
            finally:
                delivery.close()
                self.active = False
            if ids:
                self.claimed_alarm_ids = set()
                turn = bg.turn if bg else None
                if not (turn and turn.model_received_input) and not ids.intersection(self.chat.paused_tasks.alarm_tasks()):
                    reason = 'delivery unconfirmed' if turn and turn.actual_model else 'wake stopped before model dispatch'
                    self._transition_alarms(ids, 'missed', reason)
            if not self.rows or self.rows[-1].get('started_at') != started_at:
                self._append(record)
            self.active_path.unlink(missing_ok=True)

    def _finish_wake(self, record, bg, answer, *, interrupted=False, budget_exhausted=False):
        started_at = record['started_at']
        if bg and bg.stopped:
            interrupted, answer = True, answer or ''
        wake_record.finish_turn(record, bg.turn if bg else None, answer, self.chat.cfg, self.activity,
                                interrupted=interrupted, budget_exhausted=budget_exhausted)
        record['lab_files_changed'] = lab_files_changed(record['tools'])
        record['finished_at'] = now()
        record.update(self.chat.budget.wake_receipts(self.chat.cfg.id, [started_at]).get(started_at, {}))

    def finish_resumed_wake(self, run_id, bg, answer=None, failure=None):
        index = next((i for i in reversed(range(len(self.rows))) if self.rows[i].get('started_at') == run_id), None)
        if index is None:
            return
        previous = self.rows[index]
        record = {**previous, 'tools': list(previous['tools'])}
        if failure is not None:
            record.update(result='失败', result_reason=str(failure), decision='本次自主请求未完成。')
        self._finish_wake(record, bg, answer, budget_exhausted=isinstance(failure, BudgetExceeded))
        self.chat.store.rewrite_records(self.path, [index], lambda *_: record)
        self.rows[index] = record

    def _append(self, record):
        self.chat.store.append(self.path, record)
        self.rows.append(record)


def _activity_history(chat, rows):
    if not rows:
        return []
    receipts = chat.budget.wake_receipts(chat.cfg.id, (r.get('started_at') for r in rows))
    return [{**r, **receipts.get(r.get('started_at'), {})} for r in activity_deliveries(chat.store, chat.cfg, rows)]


def activity_command(chat, controller=None):
    rows = controller.rows if controller else chat.store.read_incremental(f'{chat.cfg.id}/autonomy.jsonl')
    task_line = ''.join(
        f"长期任务：{task['title']}（{task['status']}）\n最近进度/结果：{task['progress']}\n"
        f"下一步：{task['next_step']}\n等待确认：{task['waiting_for'] or '无'}\n"
        for task in map(chat.long_tasks.summary, chat.long_tasks.read_all().values()))
    if not rows:
        return task_line + ('还没有自主活动记录。' if not task_line else '')
    lines = []
    for row in reversed(_activity_history(chat, rows[-10:])):
        lines.append(f"{row.get('started_at')} | {row.get('decision') or '未留下决定'} | "
                     f"{row.get('result')}：{row.get('result_reason')} | ¥{row.get('cost_cny')}")
        if Decimal(row.get('pending_cny', '0')):
            lines[-1] += f"（待结 ¥{row['pending_cny']}）"
        if row['lab_files_changed']:
            lines.append('已留存文件：' + '、'.join(row['lab_files_changed']))
        lines.extend(f"工具：{i['tool']} | {i['path']} | {tool_state(i)}" for i in row['tools'])
        if row.get('next_step'):
            lines.append('下一步：' + row['next_step'])
    return task_line + '\n'.join(lines)
