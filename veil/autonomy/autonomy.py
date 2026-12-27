"""Service-local autonomy timer, wake controls, and durable activity log."""
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
import random
import threading
import uuid

from veil import prompts
from veil.autonomy import wake_context, wake_record
from veil.chat import tool_schemas as chat_tools
from veil.tools.tool_facts import interrupted_wake_tools, lab_files_changed, record_tool_activity
from veil.core.agent_types import (
    AUTONOMY_WAKE, GLANCE_WAKE, BudgetExceeded, EmptyReplyError, RequestFailed, RequestNotSent, TooLong, UserError,
    character_chat_text, identity_text, now,
)
from veil.core.facts import (
    activity_view, short_activity_text as _short_context_value, tool_state,
)
from veil.core.model_settings import activity_paused
from veil.paths import atomic_write_bytes
from veil.tools import approvals

MAX_CONTEXT_BYTES = 32 * 1024
WAKE_PREVIOUS_TOOL_LIMIT = 10
MAX_ALARM_DAYS = 7
MAX_ALARM_REASON_CHARS = 300
ALARM_STATES = {'pending', 'consumed', 'missed', 'cancelled'}
ALARM_HISTORY_LIMIT = 10
MAX_PENDING_ALARMS = 12
RHYTHM_MODES = ('normal', 'quieter', 'silent', 'custom')
QUIETER_FACTOR = 2.5
MIN_RHYTHM_MINUTES, MAX_RHYTHM_MINUTES = 15, 72 * 60
MIN_CUSTOM_INTERVAL, MAX_CUSTOM_INTERVAL = 30, 360
MIN_NATURAL_GAP = 20
LAB_LIST_LIMIT, LAB_PREVIEW_BYTES, LAB_PREVIEW_HEAD_BYTES = 12, 600, 300
EARLIER_ACTIVITY_COUNT = 2
STALE_TASK_DAYS = 3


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

    def clear_interrupt(self):
        self.interrupted.clear()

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
        self._recover_active()
        self._validate_rows()
        self._read_alarms()
        self._read_rhythm()
        self.active, self.claimed_wake_reason, self.missed_shown = False, None, set()
        self.claimed_alarm_ids = set()

    def _validate_rows(self):
        str_fields = ('started_at', 'finished_at', 'decision', 'reason', 'result_reason', 'current_focus', 'next_step')
        required = (*str_fields, 'tools', 'lab_files_changed', 'result', 'cost_cny')
        for row in self.rows:
            try:
                if (not isinstance(row, dict) or any(k not in row for k in required)
                        or row['result'] not in ('完成', '部分完成', '搁置', '失败', '被打断')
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

    def _read_alarms(self):
        data = _load_json(self.alarm_path, None, 'Scheduled wake state could not be read safely. Keep the data folder intact.')
        if data is None:
            return []
        if isinstance(data, dict) and 'alarms' in data:
            if not isinstance(data['alarms'], list):
                raise UserError('Scheduled wake state is incomplete. Keep the data folder intact.')
            return [self._valid_alarm(a) for a in data['alarms']]
        return [self._valid_alarm(data)]

    def _save_alarms(self, alarms):
        keep = [a for a in alarms if a['state'] == 'pending' or (a['state'] == 'missed' and not a.get('missed_reported'))]
        done = [a for a in alarms if a not in keep][-ALARM_HISTORY_LIMIT:]
        self.chat.store.replace(f'{self.chat.cfg.id}/autonomy-alarm.json', {'alarms': done + keep})

    def _pending_alarms(self):
        return sorted((a for a in self._read_alarms() if a['state'] == 'pending'), key=lambda a: self._local_time(a['at']))

    @staticmethod
    def _local_time(value):
        return datetime.fromisoformat(value).astimezone()

    def _transition_alarms(self, ids, state, reason=None):
        try:
            alarms = self._read_alarms()
            for alarm in alarms:
                if alarm['alarm_id'] in ids:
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
            chosen = [a for a in self._pending_alarms() if target == 'all' or a['alarm_id'] == target]
            if not chosen:
                return 'There is no matching scheduled wake to cancel.', '成功', 'no scheduled wake'
            try:
                self._transition_alarms({a['alarm_id'] for a in chosen}, 'cancelled')
            except UserError:
                return 'The scheduled wake could not be cancelled safely; its previous state was preserved.', '出错', 'cancel scheduled wake'
            return f'Cancelled {len(chosen)} scheduled wake(s).', '成功', 'cancel scheduled wake'
        if not self.activity.enabled():
            return 'Autonomous activity is paused. Resume it before scheduling a wake.', '被拒绝', 'set_my_alarm'
        if not isinstance(reason, str):
            return 'The reason must be one short sentence.', '被拒绝', 'set_my_alarm'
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
        if scheduled > current + timedelta(days=MAX_ALARM_DAYS):
            return f'The scheduled time cannot be more than {MAX_ALARM_DAYS} days from now.', '被拒绝', 'set_my_alarm'
        if self.quiet_enabled() and self._quiet_bounds(scheduled):
            return (identity_text(f'{scheduled.isoformat()} is inside the night quiet hours ({self.quiet_text()}) {{user_name}} set; '
                                  'no autonomous wake happens then. Choose a time outside them.', getattr(self.chat, 'cfg', None)), '被拒绝', 'set_my_alarm')
        try:
            alarms = self._read_alarms()
            if sum(a['state'] == 'pending' for a in alarms) >= MAX_PENDING_ALARMS:
                return f'You already have {MAX_PENDING_ALARMS} scheduled wakes waiting. Cancel one first.', '被拒绝', 'set_my_alarm'
            alarm = {'alarm_id': uuid.uuid4().hex[:8], 'at': scheduled.isoformat(), 'reason': reason, 'state': 'pending', 'set_at': current.isoformat()}
            self._save_alarms(alarms + [alarm])
        except OSError:
            return 'The scheduled wake could not be saved safely; the previous state was preserved.', '出错', 'set_my_alarm'
        day = self._today(scheduled)
        used, limit = self._eligible_count(day), self.activity.wake_limit(self.chat.cfg, day)
        note = (f' All {limit} wakes for that day are already used, so it will not happen; choose a later day.' if used >= limit
                else f' That day has {limit - used} of {limit} wakes left so far; regular wakes use them too.')
        return (f'Wake {alarm["alarm_id"]} is scheduled for {scheduled.isoformat()}. Your note: {reason}{note}'
                ' It rings even if your natural rhythm is set to quiet or off.', '成功', f'{scheduled.isoformat()} | {reason}')

    def _read_rhythm(self):
        data = _load_json(self.rhythm_path, None, 'Wake rhythm setting could not be read safely. Keep the data folder intact.')
        if data is None:
            return {'mode': 'normal'}
        try:
            mode = data['mode']
            until = datetime.fromisoformat(data['until']).astimezone()
            set_at = datetime.fromisoformat(data['set_at']).astimezone()
            if mode not in RHYTHM_MODES or mode == 'normal' or not isinstance(data.get('reason'), str):
                raise ValueError(mode)
            if mode == 'custom' and (type(data['interval_minutes']) is not int or not MIN_CUSTOM_INTERVAL <= data['interval_minutes'] <= MAX_CUSTOM_INTERVAL):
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
        if type(minutes) is not int or not MIN_RHYTHM_MINUTES <= minutes <= MAX_RHYTHM_MINUTES:
            return f'minutes must be a whole number from {MIN_RHYTHM_MINUTES} to {MAX_RHYTHM_MINUTES}; the setting ends by itself after that.', '被拒绝', 'adjust_my_clock'
        if not isinstance(reason, str) or not ' '.join(reason.split()) or len(reason) > MAX_ALARM_REASON_CHARS:
            return f'The reason must contain 1 to {MAX_ALARM_REASON_CHARS} characters.', '被拒绝', 'adjust_my_clock'
        record = {'mode': mode, 'until': (current + timedelta(minutes=minutes)).isoformat(), 'set_at': current.isoformat(), 'reason': ' '.join(reason.split())}
        if mode == 'custom':
            interval = args.get('interval_minutes')
            if type(interval) is not int or not MIN_CUSTOM_INTERVAL <= interval <= MAX_CUSTOM_INTERVAL:
                return f'custom needs interval_minutes from {MIN_CUSTOM_INTERVAL} to {MAX_CUSTOM_INTERVAL}.', '被拒绝', 'adjust_my_clock'
            record['interval_minutes'] = interval
        try:
            self.chat.store.replace(f'{self.chat.cfg.id}/autonomy-rhythm.json', record)
        except OSError:
            return 'The rhythm could not be changed safely; the previous setting stays.', '出错', 'adjust_my_clock'
        return (identity_text(f'Natural wake rhythm set: {self.rhythm_text()} Scheduled wakes you set still ring. '
                              "{user_name}'s daily limit and quiet hours still apply.", getattr(self.chat, 'cfg', None)), '成功', f'rhythm {mode} {minutes}min')

    def _mean_interval(self, rhythm):
        base = self.interval.total_seconds() / 60
        return {'silent': None, 'quieter': base * QUIETER_FACTOR, 'custom': float(rhythm.get('interval_minutes', base))}.get(rhythm['mode'], base)

    def rhythm_text(self):
        rhythm = self._read_rhythm()
        if rhythm['mode'] == 'normal':
            return f'normal (natural wakes about every {round(self._mean_interval(rhythm))} minutes on average).'
        left = max(int((rhythm['until'] - datetime.now().astimezone()).total_seconds() // 60), 0)
        mode = rhythm['mode']
        if mode == 'quieter':
            what = f'quieter (about every {round(self._mean_interval(rhythm))} minutes)'
        elif mode == 'silent':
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
        next_at = reference + timedelta(minutes=self._natural_wait(reference, mean))
        if rhythm['mode'] != 'normal' and next_at >= rhythm['until']:
            next_at = rhythm['until'] + timedelta(minutes=self._natural_wait(rhythm['until'], self._mean_interval({'mode': 'normal'})))
        return self.started_at + timedelta(minutes=self._natural_wait(self.started_at, mean)) if next_at < self.started_at else next_at

    def _next_wake_details(self):
        state = self.activity.snapshot()
        if not state['enabled']:
            return None, '自主活动已暂停。'
        if activity_paused(self.chat.cfg, 'autonomy'):
            return None, '自主活动未分配可用模型，已暂停，闹钟保留。'
        if self._eligible_count() >= self.daily_max_runs:
            return None, '今日自主活动次数已用完。'
        periodic = self._periodic_next_wake(state)
        if periodic is not None and self.quiet_enabled() and (bounds := self._quiet_bounds(max(periodic, datetime.now().astimezone()))):
            periodic = max(periodic, bounds[1])
        for alarm in self._pending_alarms():
            alarm_at = self._local_time(alarm['at'])
            if self.quiet_enabled() and self._quiet_bounds(alarm_at):
                continue
            if periodic is None or alarm_at <= periodic:
                return alarm_at, alarm['reason']
            break
        if periodic is None:
            rhythm = self._read_rhythm()
            return None, identity_text(f'{{character_name}} 自己暂停了自然醒，{rhythm["until"].strftime("%H:%M")} 恢复；他定的闹钟照常。', getattr(self.chat, 'cfg', None))
        return periodic, None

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
        # A paid dispatch can settle at zero and still consume its grant.
        if (pending is not None
                and not budget.wake_cost(character, wake_id)
                and not budget.wake_paid_dispatched(character, wake_id)):
            pending.release_unsent_budget_grant(wake_id)
        tools = interrupted_wake_tools(self.chat.store.read_incremental(f'{character}/tools.jsonl'), wake_id)
        self._append({
            'started_at': wake_id, 'finished_at': now(), 'decision': '服务异常停止，本次不会自动重试。', 'reason': '',
            'tools': tools, 'lab_files_changed': lab_files_changed(tools),
            'result': '部分完成' if any(i['state'] in ('成功', '已降级', '部分完成', '结果未确认') for i in tools) else '失败',
            'result_reason': '后台任务中断；存在未确认的工具结果时，必须先核实效果再继续。', 'current_focus': '',
            'next_step': '先核实所有“结果未确认”的操作及已留存文件，再继续，勿重复写入。',
            'cost_cny': str(budget.wake_cost(character, wake_id, recover_legacy=True)),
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
                end += timedelta(days=1)
            if start <= stamp < end:
                return start, end
        return None

    def in_quiet(self, stamp=None):
        return bool(self.quiet_enabled() and self._quiet_bounds(stamp or datetime.now().astimezone()))

    def wake_count_text(self):
        parts = [prompts.fill(prompts.text('autonomy.wake_count'), {'used': self._eligible_count(), 'max': self.daily_max_runs})]
        if self.quiet_enabled():
            parts.append(prompts.fill(prompts.text('autonomy.wake_quiet'), {'hours': self.quiet_text()}))
        parts.append(prompts.fill(prompts.text('autonomy.wake_rhythm'), {'rhythm': self.rhythm_text()}))
        if pending := self._pending_alarms():
            parts.append(prompts.fill(prompts.text('autonomy.wake_scheduled'), {'alarms': '; '.join(
                f'{a["alarm_id"]} at {self._local_time(a["at"]).strftime("%Y-%m-%d %H:%M")} {json.dumps(a["reason"], ensure_ascii=False)}' for a in pending)}))
        return ' '.join(parts)

    def _today(self, stamp=None):
        return stamp.date().isoformat() if stamp else self.chat.budget.clock()[:10]

    def _eligible_count(self, day=None):
        return self.activity.wake_count(self.rows, day or self._today())

    def next_wake(self):
        return self._next_wake_details()[0]

    def _wake_blocked(self, current, due_alarms):
        if self._eligible_count() >= self.daily_max_runs:
            if due_alarms:
                self._transition_alarms({a['alarm_id'] for a in due_alarms}, 'missed', 'daily wake limit reached')
            return True
        if self.in_quiet(current):
            if due_alarms:
                self._transition_alarms({a['alarm_id'] for a in due_alarms}, 'missed', 'night quiet hours')
            return True
        if quiet_ids := {a['alarm_id'] for a in due_alarms if self.in_quiet(self._local_time(a['at']))}:
            self._transition_alarms(quiet_ids, 'missed', 'night quiet hours')
            due_alarms[:] = [a for a in due_alarms if a['alarm_id'] not in quiet_ids]
        return wake_context.routes_cooling(self.chat)

    def due(self, *, allow_periodic=True):
        return self._scheduled_wake(allow_periodic, claim=False)

    def claim_due(self, *, allow_periodic=True):
        return self._scheduled_wake(allow_periodic, claim=True)

    def _scheduled_wake(self, allow_periodic, *, claim):
        if not self.activity.enabled() or activity_paused(self.chat.cfg, 'autonomy'):
            return False
        current = datetime.now().astimezone()
        alarms = [a for a in self._pending_alarms() if self._local_time(a['at']) <= current]
        if self._wake_blocked(current, alarms):
            return False
        if alarms:
            if claim:
                ids = {a['alarm_id'] for a in alarms}
                self._transition_alarms(ids, 'consumed')
                self.claimed_alarm_ids = ids
                notes = [a['reason'] for a in alarms]
                self.claimed_wake_reason = notes[0] if len(notes) == 1 else notes
            return True
        next_at = self.next_wake() if allow_periodic else None
        if next_at is None or current < next_at:
            return False
        if claim:
            self.claimed_alarm_ids.clear()
            self.claimed_wake_reason = None
        return True

    def status(self):
        next_at, next_reason = self._next_wake_details()
        history = _activity_history(self.chat, self.rows[-20:])
        last = history[-1] if history else None
        return {
            'next_wake_at': next_at.isoformat() if next_at else None,
            'next_wake_reason': '当前没有已排定的唤醒时间。' if next_at is None and next_reason is None else next_reason,
            'last_result': (f"{last['result']}：{last['result_reason']}" if last else '')[:180],
            'last_activity': last, 'activity_history': history,
            'autonomy_busy': self.active, 'wakes_today': self._eligible_count(), 'daily_max_runs': self.daily_max_runs,
            'quiet_hours': self.quiet_text() or None, 'quiet_enabled': self.quiet_enabled(), 'rhythm': self.rhythm_text(),
            'scheduled_wakes': [{'id': a['alarm_id'], 'at': a['at'], 'note': a['reason']} for a in self._pending_alarms()],
        }

    @staticmethod
    def _task_is_stale(task, stamp):
        if task.get('pending_action'):
            return False
        try:
            return stamp - datetime.fromisoformat(task['updated_at']) > timedelta(days=STALE_TASK_DAYS)
        except (KeyError, TypeError, ValueError):
            return False

    def _lab_context(self):
        lab = getattr(self.chat.files, 'lab', None)
        if not lab or not lab.is_dir() or lab.is_symlink():
            return 'Recent lab output: unavailable.'
        try:
            root = lab.resolve(strict=True)
            candidates = sorted(((p.stat().st_mtime, p) for p in root.rglob('*')
                                 if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(root)), reverse=True)
            if not candidates:
                return 'Recent lab output: no files are available.'
            lines = [f'- {p.relative_to(root).as_posix()} ({p.stat().st_size} bytes, changed {datetime.fromtimestamp(mt).astimezone().strftime("%Y-%m-%d %H:%M")})'
                     for mt, p in candidates[:LAB_LIST_LIMIT]]
            newest = candidates[0][1]
            raw = newest.read_bytes()
            head = (raw.decode('utf-8', errors='replace') if len(raw) <= LAB_PREVIEW_BYTES + LAB_PREVIEW_HEAD_BYTES else
                    raw[:LAB_PREVIEW_HEAD_BYTES].decode('utf-8', errors='replace') + '\n...\n' + raw[-LAB_PREVIEW_BYTES:].decode('utf-8', errors='replace'))
            more = len(candidates) - LAB_LIST_LIMIT
            return (prompts.text('autonomy.lab.frame') + '\n' + '\n'.join(lines)
                    + ('\n' + prompts.fill(prompts.text('autonomy.lab.more'), {'count': more}) if more > 0 else '')
                    + '\n' + prompts.fill(prompts.text('autonomy.lab.newest'), {'name': newest.relative_to(root).as_posix()}) + '\n' + head)
        except OSError:
            return 'Recent lab output: temporarily unreadable.'

    def _recall_query(self, wake_reason=None):
        stamp = datetime.now().astimezone()
        today = stamp.date().isoformat()

        def snippet(row, limit):
            return character_chat_text(row['content'], row.get('message_id')).strip()[:limit]

        history = [r for r in self.chat.model_history_events
                   if r.get('role') in ('user', 'assistant') and not r.get('recalled') and isinstance(r.get('content'), str)]
        tail = history[-3:]
        recent = '\n'.join(f'{r["role"]}: {snippet(r, 65)}' for r in tail) or '(none)'
        last_user = ''
        if not any(r['role'] == 'user' for r in tail):
            prior_user = next((r for r in reversed(history) if r['role'] == 'user'), None)
            if prior_user:
                last_user = f'\nLast user message: {snippet(prior_user, 80)}'
        task = self.chat.long_tasks.read()
        active_task = task.get('title', '')[:80] if task and task.get('status') != 'completed' and not self._task_is_stale(task, stamp) else '(none)'
        prev = activity_view(self.rows[-1]) if self.rows else None
        focus = _short_context_value((prev or {}).get('current_focus'), 80) if prev else ''
        next_step = _short_context_value((prev or {}).get('next_step'), 80) if prev else ''
        reason_line = f'\nWake reason: {_short_context_value(wake_reason, 100)}' if wake_reason else ''
        life_line = ''
        try:
            life_store = getattr(self.chat, 'life_records', None)
            if life_store is not None:
                from veil.life.life_state import due_life_clues
                clues = due_life_clues(life_store.read(), today, checks=life_store.daily_checks(),
                                       reference=stamp.isoformat())
                if clues:
                    life_line = '\nDue life items: ' + '; '.join(_short_context_value(clue, 80) for clue in clues[:3])
        except (OSError, ValueError, AttributeError):
            pass
        return (f'Recent chat:\n{recent}{last_user}{reason_line}{life_line}\nActive long task: {active_task}'
                f'\nPrevious wake focus: {focus or "(none)"}\nPrevious wake next step: {next_step or "(none)"}')[:800]

    def _threads_text(self):
        return wake_context.threads_text(*wake_context.thread_lines(self.rows)) if self.chat.cfg.autonomy.get('threads', True) and len(self.rows) >= 2 else ''

    def _reads_text(self):
        if not self.chat.cfg.autonomy.get('threads', True) or not self.rows:
            return ''
        workspace = getattr(self.chat.files, 'workspace', None)
        if not isinstance(workspace, (str, os.PathLike)):
            return ''
        try:
            tool_rows = self.chat.store.read_tail(f'{self.chat.cfg.id}/tools.jsonl', 3000)
        except (OSError, UserError, ValueError):
            return ''
        return wake_context.reads_text(wake_context.unchanged_read_lines(self.rows, tool_rows, workspace))

    def _capture_approval(self, prompt):
        bg = getattr(self.chat, 'bg', None)
        return approvals.capture_deferred_action(getattr(self.chat, 'pending_approvals', None), prompt, bg.run_id if bg else None)

    def _context(self, wake_reason=None):
        return wake_context.build_wake_context(
            self, stamp=datetime.now().astimezone(), wake_reason=wake_reason,
            max_context_bytes=MAX_CONTEXT_BYTES, previous_tool_limit=WAKE_PREVIOUS_TOOL_LIMIT, earlier_activity_count=EARLIER_ACTIVITY_COUNT)

    def _missed_alarm_text(self):
        try:
            alarms = self._read_alarms()
        except UserError:
            return ''
        missed = [a for a in alarms if a['state'] == 'missed' and not a.get('missed_reported')]
        self.missed_shown = {a['alarm_id'] for a in missed}
        return ''.join(f'The wake you scheduled for {a["at"]} did not happen ({a.get("missed_reason") or "daily wake limit reached"}). '
                       f'Your note was: {json.dumps(a["reason"], ensure_ascii=False)}\n' for a in missed)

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
        ids, self.claimed_alarm_ids = self.claimed_alarm_ids, set()
        if activity_paused(self.chat.cfg, 'autonomy'):
            try:
                if ids:
                    self._transition_alarms(ids, 'pending')
            finally:
                if state := self._background_state():
                    state.reset_claim()
            return
        started_at, self.active = now(), True
        record = {'started_at': started_at, 'finished_at': None, 'decision': '', 'reason': '', 'tools': [],
                  'lab_files_changed': [], 'result': '失败', 'result_reason': '', 'current_focus': '', 'next_step': '', 'cost_cny': '0'}
        delivery, grant, bg = ExitStack(), Decimal(0), None
        interrupted, budget_exhausted, answer = False, False, None
        try:
            bg = delivery.enter_context(self.chat.background_turn(
                started_at,
                background_state=self._background_state(),
                message_lock=getattr(self.hub, 'cond', None),
                composing_active=getattr(self.hub, 'is_user_composing', None),
                should_yield=self.should_yield,
                approval=self._capture_approval,
            ))
            atomic_write_bytes(self.active_path, (json.dumps({'started_at': started_at}) + '\n').encode('utf-8'))
            pending_approvals = getattr(self.chat, 'pending_approvals', None)
            if pending_approvals is not None and not self.should_yield():
                grant = pending_approvals.take_next_budget_grant(self.should_yield, wake_id=started_at)
            if grant:
                delivery.enter_context(self.chat.budget.granted(grant))
            run_budget = self.activity.wake_budget(self.chat.cfg, self.chat.budget)['next_run_budget_cny'] + grant
            if bg is not None:
                bg.run_budget = run_budget
            record['allocated_cny'] = str(run_budget)
            interrupted = self.should_yield()
            if interrupted:
                answer = ''
            else:
                answer = self.chat.send(self._context(wake_reason), autonomy=True,
                                        memory_query=self._recall_query(wake_reason=wake_reason))
                self._mark_missed_reported()
        except BudgetExceeded as exc:
            budget_exhausted = True
            record.update(result='搁置', result_reason=str(exc), decision='后台预算不足，本次没有继续调用。')
            if not grant and not self.should_yield() and not self.chat.budget.wake_cost(self.chat.cfg.id, started_at):
                approvals.request_autonomy_budget_shortfall(self)
        except (EmptyReplyError, RequestFailed, RequestNotSent, TooLong) as exc:
            record.update(result='失败', result_reason=str(exc), decision='本次自主请求未完成。')
        except UserError as exc:
            record.update(result='失败', result_reason=str(exc))
            raise
        finally:
            try:
                if bg and bg.stopped:
                    interrupted, answer = True, answer or ''
                self._finish_wake(record, bg.turn if bg else None, answer,
                                  interrupted=interrupted, budget_exhausted=budget_exhausted)
                if grant and not self.chat.budget.wake_paid_dispatched(self.chat.cfg.id, started_at):
                    pending_approvals.release_unsent_budget_grant(started_at)
            finally:
                delivery.close()
                self.active = False
            if not self.rows or self.rows[-1].get('started_at') != started_at:
                self._append(record)
            self.active_path.unlink(missing_ok=True)

    def _finish_wake(self, record, turn, answer, *, interrupted=False, budget_exhausted=False):
        started_at = record['started_at']
        wake_record.finish_turn(record, turn, answer, self.chat.cfg, self.activity,
                                interrupted=interrupted, budget_exhausted=budget_exhausted)
        record['lab_files_changed'] = lab_files_changed(record['tools'])
        record['finished_at'] = now()
        record.update(self.chat.budget.wake_receipts(self.chat.cfg.id, [started_at]).get(started_at, {}))

    def _wake_index(self, run_id):
        return next((i for i in reversed(range(len(self.rows))) if self.rows[i].get('started_at') == run_id), None)

    def _update_wake(self, index, record):
        self.chat.store.rewrite_records(self.path, [index], lambda *_: record)
        self.rows[index] = record

    def finish_resumed_wake(self, run_id, turn, answer=None, failure=None):
        index = self._wake_index(run_id)
        if index is None:
            return
        previous = self.rows[index]
        record = {**previous, 'tools': list(previous['tools'])}
        if failure is not None:
            record.update(result='失败', result_reason=str(failure), decision='本次自主请求未完成。')
        self._finish_wake(record, turn, answer, budget_exhausted=isinstance(failure, BudgetExceeded))
        self._update_wake(index, record)

    def finish_held_message(self, event, state):
        run_id = event['autonomy_run_id']
        index = self._wake_index(run_id)
        if index is None:
            return
        call_id = f"{event['request_id']}:{event['autonomy_tool_call_id']}"
        previous = self.rows[index]
        tools = [dict(t) for t in previous['tools']]
        item = next((t for t in tools if t.get('queued_call_id') == call_id), None)
        if item is None:
            return
        del item['queued_call_id']
        item['state'] = state
        record_tool_activity(
            self.chat.store, self.chat.cfg.id, event['request_id'], item['tool'], item['path'], state,
            call_id=call_id, detail=None, stamp=now(), metadata={}, autonomy_run_id=run_id, autonomous=True)
        record = {**previous, 'tools': tools}
        wake_record.finish_delivery(record, state)
        self._update_wake(index, record)

    def _append(self, record):
        self.chat.store.append(self.path, record)
        self.rows.append(record)


def _activity_history(chat, rows):
    if not rows:
        return []
    receipts = chat.budget.wake_receipts(chat.cfg.id, (r.get('started_at') for r in rows))
    return [{**activity_view(r), **receipts.get(r.get('started_at'), {})} for r in rows]


def activity_command(chat, controller=None):
    rows = controller.rows if controller else chat.store.read_incremental(f'{chat.cfg.id}/autonomy.jsonl')
    task = chat.long_tasks.summary()
    task_line = '' if task is None else (
        f"长期任务：{task['title']}（{task['status']}）\n最近进度/结果：{task['progress']}\n"
        f"下一步：{task['next_step']}\n等待确认：{task['waiting_for'] or '无'}\n")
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
