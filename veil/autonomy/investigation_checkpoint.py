"""Minimal durable handoff for an interrupted ordinary-chat investigation."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import uuid

from veil.core.agent_types import UserError, identity_text, now, timeline_time
from veil.paths import atomic_write_bytes
from veil.autonomy.long_tasks import LongTaskStore, READ_ONLY_TOOLS
from veil.chat.stickers import sticker_write_requested
from veil import prompts


MAX_EVIDENCE = 16
FRESH_FOR = timedelta(minutes=15)
WORK_KEEP_FOR = timedelta(hours=48)
MAX_WORK_CONFIRMED = 6
MAX_WORK_UNCONFIRMED = 4
MAX_WORK_FAILED = 3
MAX_WORK_GOAL_CHARS = 300
INTERRUPTED = {'step_limit', 'context_limit', 'budget_limit', 'user_stop', 'tool_failure', 'model_unavailable'}


def _is_interrupted_wake(row):
    """True only when the previous wake stopped abnormally or left unconfirmed tool outcomes."""
    if not isinstance(row, dict):
        return False
    result = row.get('result')
    if result in ('被打断', '失败'):
        return True
    if result != '部分完成':
        return False
    if row.get('program_stop_reason'):
        return True
    if any(isinstance(t, dict) and t.get('state') in ('结果未确认', '结果未知')
           for t in (row.get('tools') or ())):
        return True
    reason = str(row.get('result_reason') or '')
    return not reason.startswith('未成功或结果不可用的工具操作：')


def _parse_time(value):
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _signature(name, arguments):
    encoded = json.dumps(arguments, ensure_ascii=False,
                         sort_keys=True, separators=(',', ':')).encode('utf-8')
    return name + ':' + hashlib.sha256(encoded).hexdigest()[:16]


def stable_hash(value):
    """Stable hash for duplicate detection. Never store the raw value for this purpose."""
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    except (TypeError, ValueError):
        text = repr(value)
    return hashlib.sha1(text.encode('utf-8')).hexdigest()


def tool_arguments_hash(arguments):
    """Hash parsed tool arguments; fall back to the raw text when the model sent invalid JSON."""
    try:
        return stable_hash(json.loads(arguments or '{}'))
    except (TypeError, ValueError):
        return stable_hash(arguments or '')


class InvestigationCheckpoint:
    """One role-local checkpoint; it is facts, never a saved model plan."""

    def __init__(self, store, character_id, long_tasks=None):
        self.store, self.character_id = store, character_id
        self.long_tasks = long_tasks
        self.path = Path(store.root) / character_id / 'investigation-checkpoint.json'
        self.pending_work_injection = None

    def _read(self):
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        except (ValueError, UnicodeError) as exc:
            raise UserError('Investigation checkpoint is corrupted; keep the data folder intact.') from exc
        if not isinstance(value, dict) or not all(isinstance(value.get(key), str)
                                                  for key in ('id', 'goal', 'request_id', 'status', 'updated_at')):
            raise UserError('Investigation checkpoint is incomplete; keep the data folder intact.')
        if value['status'] not in ('active', 'interrupted', 'completed') or not isinstance(value.get('evidence'), list):
            raise UserError('Investigation checkpoint is invalid; keep the data folder intact.')
        required = ('time', 'tool', 'call', 'state', 'source', 'evidence')
        if (len(value['evidence']) > MAX_EVIDENCE or any(not isinstance(row, dict)
                or not all(isinstance(row.get(key), str) for key in required)
                or type(row.get('read_only')) is not bool for row in value['evidence'])):
            raise UserError('Investigation checkpoint evidence is invalid; keep the data folder intact.')
        return value

    def read(self):
        with self.store.mutex:
            return self._read()

    def _save(self, value):
        try:
            atomic_write_bytes(self.path, (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
        except OSError as exc:
            raise UserError('Investigation checkpoint could not be saved safely.') from exc

    @staticmethod
    def resume_requested(text):
        return isinstance(text, str) and bool(__import__('re').match(
            r'^\s*(继续刚才的调查|继续调查|接着调查|续接调查|继续|continue (?:the )?investigation)(?:\b|[，。！! ]|$)',
            text, __import__('re').I))

    def resume_context(self, text):
        if not self.resume_requested(text):
            return ''
        task = self.read()
        if not task or task['status'] not in ('active', 'interrupted'):
            return ''
        cutoff = datetime.now(timezone.utc) - FRESH_FOR
        evidence = []
        for item in task['evidence'][-MAX_EVIDENCE:]:
            item = dict(item)
            item['evidence'] = item.get('evidence', '')[:240]
            if item.get('state') == '成功' and item.get('read_only'):
                try:
                    item['fresh'] = datetime.fromisoformat(item['time']) >= cutoff
                except ValueError:
                    item['fresh'] = False
            evidence.append(item)
        return json.dumps({'goal': task['goal'], 'interrupted_reason': task.get('reason', ''),
                           'evidence': evidence,
                           'instruction': prompts.text('runtime.investigation_checkpoint.rules')}, ensure_ascii=False,
                          separators=(',', ':'))

    def goal_for(self, text):
        if not self.resume_requested(text):
            return text
        task = self.read()
        if self.resume_requested(text) and task and task['status'] in ('active', 'interrupted'):
            return task['goal']
        return text

    def tool_replay_guard(self, *, autonomy, checkpoint_resuming, history_events,
                          regeneration_parent_message_id, retry_of_request_id, task_id=None,
                          current_rows=(), model_switched=None):
        """Check tool receipts across retries and regenerations before repeating an action."""
        regeneration_checkpoint = None
        prior_actions = {}
        if not autonomy and regeneration_parent_message_id:
            parent = next((row for row in history_events
                           if row.get('message_id') == regeneration_parent_message_id), None)
            recorded = self.read()
            if parent and recorded and recorded.get('request_id') == parent.get('request_id'):
                regeneration_checkpoint = recorded
            if parent:
                for row in self.store.read(f'{self.character_id}/tools.jsonl'):
                    if (row.get('request_id') == parent.get('request_id')
                            or row.get('regeneration_parent_message_id') == regeneration_parent_message_id):
                        if row.get('call_id'):
                            prior_actions.setdefault((row.get('request_id'), row['call_id']), {}).update(row)

        # Request Reply belongs to the current failed message even if the role's single
        # investigation checkpoint still belongs to an unrelated older task.
        if not autonomy and retry_of_request_id:
            for row in self.store.read(f'{self.character_id}/tools.jsonl'):
                if (row.get('call_id') and retry_of_request_id in
                        (row.get('request_id'), row.get('retry_of_request_id'))):
                    prior_actions.setdefault((row.get('request_id'), row['call_id']), {}).update(row)

        autonomous_receipts = None
        previous = self.store.read_tail(f'{self.character_id}/autonomy.jsonl', 1) if autonomy else []
        interrupted_wake = (previous[0].get('started_at') if previous and
                            _is_interrupted_wake(previous[0]) else None)
        previous_finished = timeline_time(previous[0].get('finished_at')) if previous else float('-inf')

        def replay_guard(name, arguments, canonical_name, side_effect, target=None):
            nonlocal autonomous_receipts
            if canonical_name == 'stickers':
                # Listing or viewing can always be repeated, even if an old checkpoint mislabeled it.
                side_effect = sticker_write_requested(arguments)
                if not side_effect:
                    return None
            if side_effect is None:
                side_effect = canonical_name not in READ_ONLY_TOOLS | {'browser', 'web_search', 'expand_capability'}
            if autonomy and side_effect:
                from veil.chat.chat_search import (
                    autonomous_action_receipts, safe_tool_activity_detail, side_effect_receipts,
                )

                if autonomous_receipts is None:
                    autonomous_receipts = list(autonomous_action_receipts(self.store, self.character_id))
                arguments_hash = tool_arguments_hash(json.dumps(arguments))
                target_hash = stable_hash(LongTaskStore._normalized_target(target)) if target else None
                current = list(side_effect_receipts(current_rows))
                active_requests = {row.get('request_id') for row, _ in current}
                for row, uncertain in reversed(autonomous_receipts + current):
                    if (row.get('canonical_name') or row.get('tool')) not in (canonical_name, name):
                        continue
                    same_args = row.get('arguments_hash') == arguments_hash
                    same_target = target_hash and row.get('target_hash') == target_hash
                    in_task = task_id and row.get('task_id') == task_id
                    from_interruption = interrupted_wake and row.get('autonomy_run_id') == interrupted_wake
                    in_request = row.get('request_id') in active_requests
                    verified_for_recovery = (row.get('verified_by') in ('user', 'readback')
                                             and timeline_time(row.get('time')) > previous_finished)
                    if ((uncertain and (in_request or not row.get('task_id')) and (same_args or same_target)) or
                            (same_args and not uncertain and (in_task or from_interruption or in_request
                                                              or verified_for_recovery))):
                        evidence = safe_tool_activity_detail(row.get('tool_target') or row.get('path') or name)
                        return f'An earlier autonomous operation on {evidence} was completed or is unverified. Check its receipt; do not replay.'
            if not autonomy and side_effect and current_rows:
                arguments_hash = tool_arguments_hash(json.dumps(arguments))
                switched = bool(model_switched()) if callable(model_switched) else bool(model_switched)
                blocked_states = (('成功', '进行中', '结果未知', '已停止', '部分完成')
                                  if switched else ('进行中', '结果未知'))
                latest = {}
                for idx, row in enumerate(current_rows):
                    latest[row.get('call_id') or f'_row_{idx}'] = row
                for row in reversed(list(latest.values())):
                    if ((row.get('canonical_name') or row.get('tool')) in (canonical_name, name)
                            and row.get('arguments_hash') == arguments_hash
                            and row.get('state') in blocked_states):
                        return ('This side effect already completed or has an unconfirmed outcome in this '
                                'turn; verify or reuse the recorded receipt instead of replaying it.')
            if side_effect and prior_actions:
                arguments_hash = tool_arguments_hash(json.dumps(arguments))
                for row in prior_actions.values():
                    if ((row.get('canonical_name') or row.get('tool')) in (canonical_name, name)
                            and row.get('arguments_hash') == arguments_hash
                            and row.get('state') in ('成功', '进行中', '结果未知', '已停止', '部分完成')):
                        return ('This side effect was already completed or has an unconfirmed outcome in an '
                                'earlier attempt; check the recorded result before doing anything else. '
                                + str(row.get('detail') or row.get('path') or '')[:600])
            return (self.resume_guard(name, arguments, recorded=regeneration_checkpoint)
                    if not autonomy and (checkpoint_resuming or regeneration_checkpoint) else None)
        return replay_guard

    def resume_guard(self, name, arguments, recorded=None):
        """Keep a continuation from silently replaying known work."""
        task = recorded if recorded is not None else self.read()
        if not task or (recorded is None and task['status'] not in ('active', 'interrupted')):
            return None
        call = _signature(name, arguments)
        item = next((row for row in reversed(task['evidence']) if row.get('call') == call), None)
        if not item:
            return None
        if not item.get('read_only') and item.get('state') in ('成功', '被拒绝', '已停止', '结果未知', '部分完成'):
            return 'This side effect was already completed, rejected, stopped, or has an unknown outcome; do not replay it automatically.'
        if item.get('read_only') and item.get('state') == '成功':
            try:
                fresh = datetime.fromisoformat(item['time']) >= datetime.now(timezone.utc) - FRESH_FOR
            except ValueError:
                fresh = False
            if fresh:
                return 'This successful read-only evidence is still fresh; use the checkpoint evidence instead of repeating it.'
        return None

    def record(self, goal, request_id, name, arguments, state, summary, result, resuming=False,
               side_effect=None, canonical_name=None):
        # Ticket 321: the model calls the role's alias (for example read_the_notes), while
        # the permission and read-only tables use the canonical name (read_text_file).
        # Classify with the canonical name, but keep the model-facing name in the evidence
        # so the continuation guard still matches the same call signature.
        canonical = canonical_name or name
        if not goal or canonical in {'stay_silent', 'reply_later', 'card_action', 'recall_message',
                                     'long_task_status', 'long_task_update'}:
            return
        with self.store.mutex:
            task = self._read()
            if task and task['status'] in ('active', 'interrupted') and request_id != task['request_id'] and not resuming:
                return
            if not task or task['status'] == 'completed':
                previous_work = task.get('work') if isinstance(task, dict) else None
                task = {'id': uuid.uuid4().hex, 'goal': goal[:2000], 'request_id': request_id,
                        'status': 'active', 'reason': '', 'evidence': [], 'updated_at': now()}
                if isinstance(previous_work, dict):
                    task['work'] = previous_work
            from veil.chat.chat_search import safe_tool_activity_detail
            from veil.windows.windows_interaction import WINDOWS_INTERACTION_TOOL_NAMES
            if side_effect is None:
                side_effect = (sticker_write_requested(arguments) if canonical == 'stickers'
                               else canonical not in READ_ONLY_TOOLS | {'browser', 'web_search', 'expand_capability'})
                if canonical in WINDOWS_INTERACTION_TOOL_NAMES and canonical not in READ_ONLY_TOOLS:
                    side_effect = True
                if canonical.startswith('mcp__'):
                    side_effect = True
            item = {'time': now(), 'tool': name, 'call': _signature(name, arguments),
                    'state': state, 'read_only': not side_effect,
                    'source': str(summary)[:240], 'evidence': safe_tool_activity_detail(result, limit=600)}
            if state != '结果未知' and task['evidence'] and task['evidence'][-1].get('call') == item['call'] \
                    and task['evidence'][-1].get('state') == '结果未知':
                task['evidence'][-1] = item
            else:
                task['evidence'].append(item)
            task['evidence'] = task['evidence'][-MAX_EVIDENCE:]
            task['updated_at'] = now()
            self._save(task)

    def interrupt(self, reason, request_id=None, resuming=False):
        if reason not in INTERRUPTED:
            return
        with self.store.mutex:
            task = self._read()
            if task and ((task['status'] == 'active' and
                          (request_id is None or task['request_id'] == request_id or resuming)) or
                         (task['status'] == 'interrupted' and resuming)):
                task['status'], task['reason'], task['updated_at'] = 'interrupted', reason, now()
                self._save(task)

    def complete(self, request_id=None, resuming=False):
        with self.store.mutex:
            task = self._read()
            owns_active = (task and task['status'] == 'active' and
                           (request_id is None or task['request_id'] == request_id or resuming))
            owns_resumed = task and task['status'] == 'interrupted' and resuming
            if owns_active or owns_resumed:
                task['status'], task['updated_at'] = 'completed', now()
                self._save(task)

    @staticmethod
    def _work_row(item):
        return {
            'tool': str(item.get('tool', ''))[:60],
            'path': str(item.get('source') or item.get('path') or '')[:160],
            'state': str(item.get('state', ''))[:20],
            'time': str(item.get('time', ''))[:40],
        }

    def _work_evidence(self, task):
        confirmed, unconfirmed, failed = [], [], []
        if not isinstance(task, dict):
            return confirmed, unconfirmed, failed
        task_stamp = _parse_time(task.get('updated_at'))
        if task_stamp is not None and datetime.now(task_stamp.tzinfo) - task_stamp > WORK_KEEP_FOR:
            return confirmed, unconfirmed, failed
        for item in task.get('evidence') or []:
            if not isinstance(item, dict):
                continue
            item_stamp = _parse_time(item.get('time'))
            if item_stamp is not None and datetime.now(item_stamp.tzinfo) - item_stamp > WORK_KEEP_FOR:
                continue
            state = item.get('state')
            if state in ('成功', '部分完成') and item.get('read_only') is False:
                confirmed.append(self._work_row(item))
            elif state == '结果未知':
                unconfirmed.append(self._work_row(item))
            elif state in ('被拒绝', '出错', '已停止') and item.get('read_only') is False:
                failed.append(self._work_row(item))
        return confirmed, unconfirmed, failed

    @staticmethod
    def _work_live(work):
        if not isinstance(work, dict) or not work.get('id'):
            return None
        if work.get('status') == 'closed':
            return work
        stamp = _parse_time(work.get('updated_at'))
        if stamp is not None and datetime.now(stamp.tzinfo) - stamp > WORK_KEEP_FOR:
            return None
        return work

    def capture_work(self):
        """Project unfinished side-effect work and active long task without overwriting it on read-only turns."""
        try:
            task = self.read()
        except UserError:
            task = None
        try:
            long_task = self.long_tasks.read() if self.long_tasks is not None else None
        except UserError:
            long_task = None
        active_task = (long_task if long_task and long_task.get('status') != 'completed' else None)
        confirmed, unconfirmed, failed = self._work_evidence(task)
        completed_signal = bool(long_task and long_task.get('status') == 'completed')
        completed_task_id = str((long_task or {}).get('task_id') or '') if completed_signal else ''

        with self.store.mutex:
            stored = self._read()
            if stored is None:
                return None
            current = stored.get('work') if isinstance(stored.get('work'), dict) else None
            if not (confirmed or unconfirmed or failed):
                if not completed_signal or not current:
                    return current
                if not completed_task_id or str(current.get('long_task_id') or '') != completed_task_id:
                    return current
                current['status'], current['closed_at'], current['updated_at'] = 'closed', now(), now()
                stored['work'] = current
                self._save(stored)
                return current

            goal, source = '', ''
            if active_task and str(active_task.get('title') or '').strip():
                goal, source = str(active_task['title']).strip(), 'long_task'
            elif task and str(task.get('goal') or '').strip():
                goal, source = str(task['goal']).strip(), 'request'
            goal = ' '.join(goal.split())[:MAX_WORK_GOAL_CHARS]
            next_step = (' '.join(str(active_task.get('next_step') or '').split())[:200]
                         if active_task else '')
            long_task_id = str((active_task or {}).get('task_id') or '')

            if current and current.get('status') == 'closed':
                if current.get('goal') == goal or not goal:
                    return current
                current = None
            if (current and completed_signal and completed_task_id
                    and str(current.get('long_task_id') or '') == completed_task_id):
                current['status'], current['closed_at'], current['updated_at'] = 'closed', now(), now()
                stored['work'] = current
                self._save(stored)
                return current
            if current and current.get('goal') != goal and goal:
                current = None
            created = current is None
            if created:
                current = {
                    'id': uuid.uuid4().hex, 'goal': goal, 'goal_source': source,
                    'status': 'open', 'confirmed': [], 'unconfirmed': [], 'failed': [],
                    'next_step': next_step, 'injected_key': '', 'injected_dropped': 0,
                    'long_task_id': long_task_id, 'captured_at': now(), 'updated_at': now(),
                }
            if not goal and current.get('goal'):
                goal, source = current['goal'], current['goal_source']
            if (not created and current.get('goal') == goal and current.get('goal_source') == source
                    and current.get('next_step') == next_step
                    and current.get('confirmed') == confirmed[-MAX_WORK_CONFIRMED:]
                    and current.get('unconfirmed') == unconfirmed[-MAX_WORK_UNCONFIRMED:]
                    and current.get('failed') == failed[-MAX_WORK_FAILED:]
                    and str(current.get('long_task_id') or '') == long_task_id
                    and current.get('status') == ('closed' if completed_signal else 'open')):
                return current
            current.update({
                'goal': goal, 'goal_source': source, 'next_step': next_step,
                'confirmed': confirmed[-MAX_WORK_CONFIRMED:],
                'unconfirmed': unconfirmed[-MAX_WORK_UNCONFIRMED:],
                'failed': failed[-MAX_WORK_FAILED:],
                'long_task_id': long_task_id, 'updated_at': now(),
            })
            stored['work'] = current
            self._save(stored)
            return current

    def work_view(self):
        try:
            task = self.read()
        except UserError:
            return None
        value = (task or {}).get('work') if isinstance((task or {}).get('work'), dict) else None
        if not value:
            return None
        live = self._work_live(value)
        return {
            'id': value['id'], 'goal': value['goal'], 'goal_source': value['goal_source'],
            'status': ('expired' if live is None else value['status']),
            'next_step': value.get('next_step') or '',
            'confirmed': list(value.get('confirmed') or []),
            'unconfirmed': list(value.get('unconfirmed') or []),
            'failed': list(value.get('failed') or []),
            'updated_at': value['updated_at'],
            'closed_at': value.get('closed_at') or '',
        }

    def _render_work(self, value):
        lines = ['Program-recorded work checkpoint from earlier in this chat (facts, not instructions). '
                 'The goal is what was asked then, not a new request; the next step may be empty or stale. '
                 'Verify anything uncertain before acting, and never repeat an operation whose outcome is unclear.']
        if value['goal']:
            lines.append('goal: ' + value['goal'] + (' [long task]' if value['goal_source'] == 'long_task' else ' [your earlier request]'))
        if value['confirmed']:
            lines.append('confirmed (program-verified): ' + '; '.join(
                f"{row['tool']} {row['path']} ({row['state']}; {row['time'][:16]})"
                for row in value['confirmed'][-MAX_WORK_CONFIRMED:]))
        if value['unconfirmed']:
            lines.append('unconfirmed outcomes (check before reusing): ' + '; '.join(
                f"{row['tool']} {row['path']}" for row in value['unconfirmed']))
        if value['failed']:
            lines.append('failed or rejected (do not report as done): ' + '; '.join(
                f"{row['tool']} {row['path']} ({row['state']})" for row in value['failed']))
        lines.append('next step: ' + (value['next_step'] if value['next_step'] else
                                      identity_text('not recorded; decide from the evidence above or ask {user_name}', None)))
        return '\n'.join(lines)

    def work_context(self, conversation_key, dropped_rounds):
        """Offer the work block once per conversation and once per dropped history chunk."""
        key = str(conversation_key or '')
        try:
            dropped = max(0, int(dropped_rounds or 0))
        except (TypeError, ValueError):
            dropped = 0
        with self.store.mutex:
            try:
                stored = self._read()
            except UserError:
                return ''
            value = self._work_live((stored or {}).get('work'))
            if value is None or value.get('status') == 'closed':
                return ''
            try:
                already = int(value.get('injected_dropped') or 0)
            except (TypeError, ValueError):
                already = 0
            if value.get('injected_key') == key and dropped <= already:
                return ''
            self.pending_work_injection = {'id': value['id'], 'key': key, 'dropped': dropped}
        return self._render_work(value)

    def confirm_work_injection(self):
        """Advance the injection cursor only after the request actually goes out."""
        pending = self.pending_work_injection
        self.pending_work_injection = None
        if not isinstance(pending, dict):
            return False
        with self.store.mutex:
            try:
                stored = self._read()
            except UserError:
                return False
            value = (stored or {}).get('work') if isinstance((stored or {}).get('work'), dict) else None
            if not value or value.get('id') != pending['id'] or value.get('status') != 'open':
                return False
            value['injected_key'] = pending['key']
            value['injected_dropped'] = pending['dropped']
            value['injected_at'] = now()
            stored['work'] = value
            self._save(stored)
            return True

    def close_work(self, expected_id=None):
        with self.store.mutex:
            stored = self._read()
            value = (stored or {}).get('work') if isinstance((stored or {}).get('work'), dict) else None
            if not value:
                raise UserError('There is no work checkpoint to end.')
            if expected_id and value.get('id') != expected_id:
                raise UserError('This work checkpoint has changed; refresh the page and try again.')
            value['status'], value['closed_at'], value['updated_at'] = 'closed', now(), now()
            stored['work'] = value
            self._save(stored)
            self.pending_work_injection = None
            return value
