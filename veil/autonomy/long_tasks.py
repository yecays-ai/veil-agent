"""Single, role-local durable long task state for autonomous activities."""
from veil.paths import atomic_write_bytes
from veil.tools.recorded_tools import normalized_target, recorded_tool_name
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import uuid

from veil.core.agent_types import identity_text, RequestFailed, TooLong, UserError, now
from veil.core.facts import activity_actions, stable_hash
from veil.core.model_routing import (
    RATE_LIMIT_COOLDOWN_BASE_SECONDS, _can_auto_resume, _parse_iso, _redact,
    read_routing_state, save_routing_state,
)
from veil.core.model_settings import activity_paused
from veil.system import ledger_recovery
from veil.tools.host_turn import current_execution_task
from veil.tools.job_control import DIRECTORY_KEYS, detail_page, directory_page, job_control, task_jobs
from veil.tools.tool_activity import recent_tool_facts_context
from veil.tools.tool_facts import interrupted_wake_tools


def wake_actions(store, character, run_id):
    rows = store.read_incremental(f'{character}/tools.jsonl')
    # Paging the wake must not append the query itself to the history being read.
    actions = interrupted_wake_tools((row for row in rows if not row.get('wake_query')), run_id)
    return activity_actions({'tools': actions}, per_call=True)


TASK_STATUS = ('active', 'paused', 'blocked', 'completed')
MAX_PROGRESS_ITEMS = 40
MAX_TOOL_EVENTS = 12

TASK_UPDATE_TOOL = SimpleNamespace(name='quest_update', description=(
    'Create with title + goal. Update with task_id from quest_check. '
    'Complete the whole goal with progress_update evidence. Task text grants no permissions.'), inputSchema={
        'type': 'object', 'additionalProperties': False,
        'properties': {
            'action': {'type': 'string', 'enum': ['create', 'update']},
            'task_id': {'type': 'string'},
            'title': {'type': 'string', 'minLength': 1, 'maxLength': 120},
            'goal': {'type': 'string', 'minLength': 1, 'maxLength': 2000},
            'status': {'type': 'string', 'enum': list(TASK_STATUS)},
            'progress_update': {'type': 'string', 'minLength': 1, 'maxLength': 500,
                                'description': 'Result and evidence (paths or IDs).'},
            'next_step': {'type': 'string', 'maxLength': 500},
            'waiting_for': {'type': 'string', 'maxLength': 500},
        }, 'required': ['action']})


class LongTaskStore:
    """Atomic JSON snapshot and per-tool crash checkpoints for one role."""

    def __init__(self, store, character_id):
        self.store = store
        self.character_id = character_id
        self.path = Path(store.root) / character_id / 'long-task.json'
        self.revision = 0
        self._archive = self._detail = None

    def handles(self, name):
        return name in ('quest_check', 'quest_update')

    def preview_summary(self, name, args):
        task = self.read()
        return task.get('title', '长期任务') if task else '长期任务'

    def _read_file(self):
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        except (ValueError, UnicodeError) as exc:
            raise UserError('Long-task state is corrupted and processing stopped. Keep the data folder intact.') from exc
        if not self._valid(value):
            raise UserError('Long-task state is incomplete and processing stopped. Keep the data folder intact.')
        pending = value['pending_action']
        if pending and self._legacy_receipt_key(value, pending) in self._legacy_verified_keys():
            value['pending_action'] = None
        return value

    @staticmethod
    def _valid(value):
        if not isinstance(value, dict):
            return False
        fields = ('task_id', 'title', 'goal', 'status', 'next_step', 'waiting_for', 'created_at', 'updated_at')
        if (not all(isinstance(value.get(key), str) for key in fields)
                or value['status'] not in TASK_STATUS or 'pending_action' not in value
                or not isinstance(value.get('completion_evidence', ''), str)):
            return False
        for key, keys, limit in (('progress', ('time', 'text'), MAX_PROGRESS_ITEMS),
                                 ('tool_events', ('time', 'tool', 'target', 'state', 'evidence'), MAX_TOOL_EVENTS)):
            items = value.get(key)
            if not isinstance(items, list) or len(items) > limit:
                return False
            if not all(isinstance(item, dict) and all(isinstance(item.get(k), str) for k in keys) for item in items):
                return False
        if (pending := value['pending_action']) is not None:
            if (not isinstance(pending, dict)
                    or not all(isinstance(pending.get(key), str)
                               for key in ('started_at', 'tool', 'target'))
                    or not all(isinstance(pending.get(key, ''), str)
                               for key in ('operation_id', 'normalized_target', 'verified_by', 'verified_sha256', 'state'))
                    or ((step := pending.get('verified_in_step')) is not None and (type(step) is not int or step < 0))):
                return False
        try:
            datetime.fromisoformat(value['created_at'])
            datetime.fromisoformat(value['updated_at'])
            return True
        except ValueError:
            return False

    def read(self):
        with self.store.mutex:
            return self._read_file()

    def user_paused(self, starting_task):
        task = self.read()
        return bool(task and task['status'] == 'paused' and task.get('updated_by') == 'user'
                    and (not starting_task or task['task_id'] != starting_task['task_id']
                         or starting_task['status'] == 'active'))

    def _save(self, task):
        if not self._valid(task):
            raise UserError('Long-task state validation failed; the previous valid version was preserved.')
        data = (json.dumps(task, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        try:
            atomic_write_bytes(self.path, data, mode=None, sync_parent=False)
            self.revision += 1
        except OSError as exc:
            raise UserError('Long-task state could not be saved safely; the previous version was preserved.') from exc

    @staticmethod
    def _full_progress(task, archived):
        committed = task.get('archived_steps', 0)
        return [{'time': r['time'], 'text': r['text']} for r in archived
                if r.get('task_id') == task['task_id'] and r.get('number', 0) <= committed] + task.get('progress', [])

    def _summary(self, task, *, archived=None):
        summary = {key: task[key] for key in ('task_id', 'title', 'goal', 'status', 'next_step',
                                               'waiting_for', 'created_at', 'updated_at')}
        summary['pending_action'] = self._pending_view(task['pending_action'], task['task_id'])
        summary['completion_evidence'] = task.get('completion_evidence', '')
        summary['progress'] = task['progress'][-3:] if archived is None else self._full_progress(task, archived)
        events = task['tool_events'] if archived is not None else task['tool_events'][-4:]
        summary['tool_events'] = [self._model_event(event) for event in events]
        return summary

    def status_text(self, task=None, *, detail=False):
        task = self.read() if task is None else task
        if not task:
            return 'There is no active long-term task.'
        if not detail:
            return json.dumps(self._summary(task), ensure_ascii=False, separators=(',', ':'))
        with self.store.mutex:
            stamp, rows = self._archive_rows('progress-archive')
            key = (stamp, task)
            if not self._detail or self._detail[0] != key:
                self._detail = key, json.dumps(self._summary(task, archived=rows), ensure_ascii=False, separators=(',', ':'))
            return self._detail[1]

    def _archive_rows(self, kind):
        state, extra = self.store.incremental_state(f'{self.character_id}/long-task-{kind}.jsonl')
        if not state:
            return None, ()
        rows = state['rows']
        return (state['gen'], len(rows), extra), rows + extra if extra else rows

    @staticmethod
    def _model_event(event):
        event = {**event, 'tool': recorded_tool_name(event)}
        labels = {'经检查确认': 'verified by inspection', '被拒绝': 'rejected',
                  '成功，需核实': 'succeeded; verification required', '结果不确定': 'outcome uncertain',
                  '无法核实，已阻塞': 'unverifiable; task marked blocked'}
        if event.get('state') in labels:
            event['state'] = labels[event['state']]
        if event.get('evidence', '').startswith('工具返回状态：'):
            event['evidence'] = event['evidence'].replace('工具返回状态：', 'Tool returned state: ', 1)
        return event

    @staticmethod
    def _operation_id(task_id, pending):
        operation_id = pending.get('operation_id')
        if operation_id:
            return operation_id
        legacy = '\\x1f'.join((task_id, pending['started_at'], pending['tool'], pending['target']))
        return hashlib.sha256(legacy.encode('utf-8')).hexdigest()[:32]

    @staticmethod
    def _pending_view(pending, task_id):
        if not pending:
            return None
        result = {key: pending[key] for key in ('started_at', 'tool', 'target', 'state') if key in pending}
        result['operation_id'] = LongTaskStore._operation_id(task_id, pending)
        return LongTaskStore._model_event(result)

    def _archived_tasks(self, current_id=None):
        with self.store.mutex:
            stamp, rows = self._archive_rows('history')
            if not self._archive or self._archive[0] != stamp:
                tasks = self._latest_tasks(rows)
                ids = list(reversed(tasks))
                self._archive = stamp, tasks, ids, stable_hash(ids)
            _, tasks, ids, version = self._archive
            if current_id in tasks:
                ids = [key for key in ids if key != current_id]
                version = stable_hash(ids)
            return tasks, ids, version

    def invoke(self, name, args, *, jobs=None, owner=False, task_control=False, should_stop=None, wake_id=None):
        if name == 'quest_check':
            if 'job_id' in args or args.get('action') == 'list':
                return job_control(jobs, args, owner=owner, task_id=current_execution_task() if task_control else None, should_stop=should_stop)
            task, task_id = self.read(), current_execution_task()
            if args.get('action') == 'history' and args.keys() <= DIRECTORY_KEYS and (owner or wake_id):
                archive, ids, version = self._archived_tasks(task['task_id'] if task else None)
                return directory_page(args, 'tasks', ids, archive.get, ('task_id', 'title', 'status', 'updated_at'), version=version)
            if args.get('action') == 'detail' and args.keys() <= {'action', 'wake', 'offset', 'limit', 'task_id'}:
                if 'task_id' in args:
                    if not (owner or wake_id) or 'wake' in args:
                        return 'Use an archived task ID from history without wake.', '被拒绝', name
                    archive, _, _ = self._archived_tasks()
                    task = archive.get(args['task_id']) if isinstance(args['task_id'], str) else None
                    if not self._valid(task):
                        return 'Archived task not found or incomplete. Check history.', '被拒绝', name
                if args.get('wake') is True and wake_id:
                    raw = json.dumps(wake_actions(self.store, self.character_id, wake_id), ensure_ascii=False)
                    key, field, version, label = wake_id, 'wake_id', wake_id, name
                elif task and args.get('wake', False) is False:
                    raw = self.status_text(task, detail=True)
                    key, field, version, label = task['task_id'], 'task_id', task['updated_at'], task['title']
                else:
                    return 'No matching task or current wake.', '被拒绝', name
                return detail_page(args, key, raw, version, field, label,
                                   {'archived': True} if 'task_id' in args else None)
            if args and args != {'action': 'status'}:
                return 'Use status, detail for an existing task, or job_id for a job.', '被拒绝', name
            if not task_id:
                return self.status_text(task), '成功', task['title'] if task else '长期任务'
            current = self._summary(task) if task else {}
            current.update(execution_task_id=task_id, background_jobs=task_jobs(jobs, task_id))
            rows = (row for row in self.store.read_incremental(f'{self.character_id}/tools.jsonl')
                    if isinstance(row, dict) and row.get('execution_task_id') == task_id)
            if receipts := recent_tool_facts_context(rows):
                current['execution_receipts'] = receipts
            return json.dumps(current, ensure_ascii=False, separators=(',', ':')), '成功', current.get('title', '长期任务')
        if not isinstance(args, dict) or args.get('action') not in ('create', 'update'):
            return 'Choose create or update.', '被拒绝', '长期任务'
        with self.store.mutex:
            try:
                return self._update(args, self._read_file())
            except ValueError as exc:
                return str(exc), '被拒绝', '长期任务'

    def desktop_detail(self, task_id):
        with self.store.mutex:
            task = self.read()
            if not task or task['task_id'] != task_id:
                task = self._archived_tasks()[0].get(task_id)
            if task:
                return {**task, 'progress': self._full_progress(task, self._archive_rows('progress-archive')[1])}

    def edit_from_desktop(self, task_id, body):
        if body.keys() - {'id', 'title', 'content', 'state', 'progress_update', 'expected_revision'}:
            raise ValueError('invalid long task edit')
        with self.store.mutex:
            task = self._read_file()
            if not task or task['task_id'] != task_id or task['status'] == 'completed':
                raise ValueError('long task is no longer editable')
            revision = task.get('edit_revision', 0)
            if body.get('expected_revision') not in (None, revision):
                raise ValueError('任务内容已更新，请重新打开后再保存。')
            if 'title' in body or 'content' in body:
                title, goal = body.get('title', task['title']), body.get('content', task['goal'])
                if not self._valid_text(title, 120) or not self._valid_text(goal, 2000):
                    raise ValueError('invalid long task title or goal')
                task.update(title=title.strip(), goal=goal.strip(), edit_revision=revision + 1)
            if 'state' in body:
                self._apply_progress(task, body['state'], body.get('progress_update'))
            if body.keys() & {'title', 'content', 'state'}:
                task.update(updated_at=now(), updated_by='user')
                self._save(task)
            return task

    @staticmethod
    def _valid_text(value, limit):
        return isinstance(value, str) and 0 < len(value.strip()) <= limit

    def _apply_progress(self, task, status, progress):
        if status is not None and status not in TASK_STATUS:
            raise ValueError('The task status is invalid. Choose active, paused, blocked, or completed.')
        if progress is not None and (not isinstance(progress, str) or not progress.strip() or len(progress) > 500):
            raise ValueError('Progress must include a concise, confirmed result and its evidence, within the 500-character limit.')
        if status == 'completed' and not progress:
            task['completion_evidence'] = '用户手动标记完成。'
        elif progress:
            items = task['progress']
            if len(items) >= MAX_PROGRESS_ITEMS and status == 'completed':
                task['completion_evidence'] = progress.strip()
            else:
                if len(items) >= MAX_PROGRESS_ITEMS:
                    # The task file commits the count. A failed save can leave one uncommitted archive row.
                    number = task['archived_steps'] = task.get('archived_steps', 0) + 1
                    path = f'{self.character_id}/long-task-progress-archive.jsonl'
                    rows = self.store.read_tail(path, 1)
                    oldest = items.pop(0)
                    if not rows or (rows[-1].get('task_id'), rows[-1].get('number')) != (task['task_id'], number):
                        self.store.append(path, {'task_id': task['task_id'], 'title': task['title'], 'number': number, **oldest})
                items.append({'time': now(), 'text': progress.strip()})
        if status == 'blocked' and task['pending_action'] and task['status'] != 'blocked':
            pending = task['pending_action']
            task['tool_events'].append({'time': now(),
                'operation_id': self._operation_id(task['task_id'], pending),
                'tool': pending['tool'], 'target': pending['target'], 'state': '无法核实，已阻塞',
                'evidence': identity_text('{character_name} marked the task blocked because this operation could not be verified.', None)})
            task['tool_events'] = task['tool_events'][-MAX_TOOL_EVENTS:]
        if status is not None:
            task['status'] = status

    def _update(self, args, existing):
        creating = args['action'] == 'create'
        excluded = {'task_id'} if creating else {'title', 'goal'}
        if args.keys() - TASK_UPDATE_TOOL.inputSchema['properties'].keys() or args.keys() & excluded:
            raise ValueError('Use title and goal for create, task_id for update.')
        if creating:
            title, goal = args.get('title'), args.get('goal')
            if not self._valid_text(title, 120) or not self._valid_text(goal, 2000):
                raise ValueError('Create requires a title (1–120 characters) and goal (1–2,000 characters).')
            if existing and existing['status'] != 'completed' and not (existing['status'] == 'blocked' and existing['pending_action']):
                return (f"An unfinished task already exists ({existing['task_id']}: {existing['title']}, "
                        f"status: {existing['status']}); it cannot be replaced.", '被拒绝', existing['title'])
            task = {'task_id': uuid.uuid4().hex, 'title': title.strip(), 'goal': goal.strip(),
                    'status': 'active', 'progress': [], 'next_step': '', 'waiting_for': '',
                    'tool_events': [], 'pending_action': None, 'completion_evidence': '', 'created_at': now()}
        else:
            task = existing
            if not task or task['task_id'] != args.get('task_id'):
                raise ValueError('The current task does not exist or the task ID does not match.')
            if task['status'] == 'paused' and task.get('updated_by') == 'user':
                raise ValueError('The user paused this task. Resume it in the task panel before continuing.')
            if task['status'] == 'completed':
                raise ValueError('This task is complete. Create a new task for further work.')
        progress, status = args.get('progress_update'), args.get('status')
        if status == 'completed':
            if not progress:
                raise ValueError('To mark the task complete, include verifiable final-result evidence in this progress_update.')
            if task['pending_action']:
                raise ValueError('The task cannot be marked complete while an operation remains unverified.')
        for key in args.keys() & {'next_step', 'waiting_for'}:
            if not isinstance(args[key], str) or len(args[key]) > 500:
                raise ValueError(f'{key} must be 500 characters or fewer.')
            task[key] = args[key].strip()
        self._apply_progress(task, status, progress)
        task.update(updated_at=now(), updated_by='character')
        if creating and existing:
            if existing not in self.history():
                self.store.append(f'{self.character_id}/long-task-history.jsonl', existing)
        self._save(task)
        message = f"Long task created with ID {task['task_id']}." if creating else f"Long task updated; status: {task['status']}."
        return message, '成功', task['title']

    @staticmethod
    def checkpoint_target(name, args, fallback):
        """Use stable targets for replay checks because a successful edit can change its display title."""
        if name.startswith('mcp__') and isinstance(args, dict):
            encoded = json.dumps(args, sort_keys=True, separators=(',', ':')).encode('utf-8')
            return name + ':' + hashlib.sha256(encoded).hexdigest()
        if name in {'hold', 'trace_mem'} and isinstance(args, dict):
            memory_id = args.get('bucket_id') or args.get('target_id')
            if isinstance(memory_id, str) and memory_id.strip():
                return memory_id
        if name == 'read_memory' and isinstance(args, dict):
            memory_id = args.get('memory_id')
            if isinstance(memory_id, str) and memory_id.strip():
                return memory_id
        if name == 'scribble' and isinstance(args, dict) and args.get('operation') == 'move':
            destination = args.get('destination')
            if isinstance(destination, str) and destination.strip():
                return destination
        return fallback

    @staticmethod
    def _legacy_receipt_key(record, pending):
        task_id = record['task_id']
        return 'legacy-long-task:' + task_id, LongTaskStore._operation_id(task_id, pending)

    def _legacy_verified_keys(self):
        return {(row.get('request_id'), row.get('call_id'))
                for row in self.store.read_incremental(f'{self.character_id}/tools.jsonl')
                if isinstance(row, dict) and row.get('verified_by') == 'user'
                and str(row.get('request_id') or '').startswith('legacy-long-task:')}

    @staticmethod
    def _latest_tasks(rows):
        snapshots = {}
        for row in rows:
            if isinstance(row, dict) and isinstance(task_id := row.get('task_id'), str):
                snapshots.pop(task_id, None)
                snapshots[task_id] = row
        return snapshots

    def history(self, limit=None):
        """Keep the latest snapshot of each archived task, in archive order."""
        path = f'{self.character_id}/long-task-history.jsonl'
        if limit is None:
            return list(self._archived_tasks()[0].values())
        scan = limit
        while True:
            rows = self.store.read_tail(path, scan)
            snapshots = self._latest_tasks(rows)
            if len(snapshots) >= limit or len(rows) < scan:
                return list(snapshots.values())[-limit:]
            scan *= 2

    def legacy_unknown_actions(self):
        """Project unresolved historical receipts from live and archived tasks."""
        task = self.read()
        history = [record for record in self.history()
                   if not task or record['task_id'] != task['task_id']]
        pending_actions = [(record, record['pending_action']) for record in [task, *history]
                           if isinstance(record, dict) and record.get('pending_action')]
        if not pending_actions:
            return
        verified = self._legacy_verified_keys()
        for record, pending in pending_actions:
            request_id, call_id = self._legacy_receipt_key(record, pending)
            if (request_id, call_id) not in verified:
                yield {'request_id': request_id, 'call_id': call_id, 'time': pending['started_at'],
                       'tool': recorded_tool_name(pending), 'target': pending['target'],
                       'target_key': pending.get('normalized_target') or normalized_target(pending['target'])}

    def legacy_replay_refusal(self, name, target):
        """A historical unknown receipt blocks only its operation, not new work."""
        normalized = normalized_target(target)
        if any(item['tool'] == name and item['target_key'] == normalized
               for item in self.legacy_unknown_actions()):
            return 'A prior operation on this target has an unknown outcome. Verify it without repeating it.'
        return None

    def summary(self):
        task = self.read()
        if not task:
            return None
        last = task['progress'][-1]['text'] if task['progress'] else identity_text('尚无经 {character_name} 确认的阶段成果。', None)
        pending = task['pending_action']
        if task['status'] == 'completed':
            last = task.get('completion_evidence') or last
        elif pending:
            last = f"待核实操作：{recorded_tool_name(pending)}（{pending['target']}）"
        elif task['tool_events']:
            event = task['tool_events'][-1]
            if event['state'] == '经检查确认':
                last = f"已核实：{recorded_tool_name(event)} {event['target']}"
            elif event['state'] == '被拒绝':
                last = f"上次操作未执行：{recorded_tool_name(event)} {event['target']}"
            elif event['state'] == '无法核实，已阻塞':
                last = f"无法核实，已标记阻塞：{recorded_tool_name(event)} {event['target']}"
        return {'title': task['title'], 'status': task['status'], 'progress': last,
                'next_step': task['next_step'], 'waiting_for': task['waiting_for']}


DEFAULT_MAX_RESUME_ATTEMPTS = 3


class PausedTasks:
    """Own paused records; persist atomically alongside candidate cooldowns."""

    def __init__(self, router, budget, character_id):
        self.router, self.store = router, budget.store
        self.budget, self.character_id = budget, character_id
        self.path = router.path
        self._claimed_task_id = None

    def paused_task(self, task_id=None):
        with self.store.mutex:
            state = read_routing_state(self.path)
        return self.find(state, task_id)

    def _charges(self, run_id):
        if not run_id:
            return {}
        return self.budget.wake_receipts(self.character_id, [run_id]).get(run_id, {})

    def find(self, state, task_id=None):
        task = self._find(state, task_id)
        if task:
            return {**task, **self._charges(task.get('autonomy_run_id'))}

    def _earliest_resume_after(self, chat, role, state):
        now_dt = self.router._now()
        earliest = None
        for item in self.router._candidates_for_role(chat.cfg, role):
            health = self.router.candidate_health(item['id'], item['provider'], state)
            until = _parse_iso(health.get('cooldown_until'))
            if until and until > now_dt:
                if earliest is None or until < earliest:
                    earliest = until
        return (earliest or (now_dt + timedelta(seconds=RATE_LIMIT_COOLDOWN_BASE_SECONDS))).isoformat()

    def save_paused_task(self, chat, *, role, autonomy, request_id, goal, input_text,
                         failure_reason, failed_candidates=(),
                         cost_cny='0', task_id='', reply_route=None, reply_origin=None):
        run_id = chat.bg.run_id if autonomy and chat.bg else None
        charges = self._charges(run_id)
        with self.store.mutex:
            state = read_routing_state(self.path)
            if autonomy and chat.bg and chat.bg.stopped:
                return None
            pending = self._records(state)
            existing = next((task for task in pending if task['request_id'] == str(request_id or '')
                             and task['status'] in ('waiting', 'resuming')), None)
            same_task = existing is not None
            attempts = int(existing.get('resume_attempts', 0)) if same_task else 0
            max_attempts = int(existing.get('max_resume_attempts', DEFAULT_MAX_RESUME_ATTEMPTS)) if same_task else DEFAULT_MAX_RESUME_ATTEMPTS
            status = ('exhausted' if attempts >= max_attempts or not _can_auto_resume(failed_candidates)
                      else 'waiting')
            now_iso = self.router._now().isoformat()
            record = {
                'id': existing['id'] if same_task else uuid.uuid4().hex,
                'created_at': existing['created_at'] if same_task else now_iso,
                'updated_at': now_iso,
                'role': role,
                'autonomy': bool(autonomy),
                'autonomy_run_id': run_id,
                'autonomy_base_budget': (
                    str(max(Decimal(0), chat.bg.run_budget - chat.budget.current_grant()))
                    if autonomy and chat.bg and chat.bg.run_budget is not None else None
                ),
                'request_id': str(request_id or ''),
                'reply_route': reply_route, 'reply_origin': reply_origin,
                'task_id': str(task_id or ''),
                'goal': str(goal or ''),
                'input_text': str(input_text or ''),
                'cost_cny': str(cost_cny), **charges,
                'failure_reason': _redact(failure_reason),
                'failed_candidates': list(failed_candidates or ())[:10],
                'resume_after': self._earliest_resume_after(chat, role, state),
                'status': status,
                'resume_attempts': attempts,
                'max_resume_attempts': max_attempts,
            }
            if same_task:
                pending[pending.index(existing)] = record
            else:
                pending[:] = [task for task in pending if task['status'] in ('waiting', 'resuming')]
                pending.append(record)
            self._save(state)
            return record

    @staticmethod
    def _records(state):
        tasks = state.get('paused_tasks')
        if not isinstance(tasks, list):
            old = state.pop('paused_task', None)
            tasks = state['paused_tasks'] = [old] if isinstance(old, dict) else []
        return tasks

    def _save(self, state):
        state.pop('paused_task', None)
        save_routing_state(self.path, state)

    @classmethod
    def _find(cls, state, task_id=None):
        tasks = cls._records(state)
        if task_id:
            return next((task for task in tasks if task['id'] == task_id), None)
        return next((task for task in tasks if task['status'] == 'resuming'),
                    next((task for task in tasks if task['status'] == 'waiting'), tasks[-1] if tasks else None))

    def has_paused_tasks(self):
        try:
            state = read_routing_state(self.path)
        except UserError:
            return False
        return any(task['status'] in ('waiting', 'resuming') for task in self._records(state))

    def cancel_paused_task(self, reason='user_cancelled', task_id=None, request_id=None):
        """Cancel all pending runs unless a particular task or request was selected."""
        with self.store.mutex:
            state = read_routing_state(self.path)
            changed = False
            for task in self._records(state):
                if task_id is not None and task['id'] != task_id:
                    continue
                if request_id is not None and task.get('request_id') != request_id:
                    continue
                if task['status'] in ('waiting', 'resuming'):
                    task.update(status='cancelled', cancel_reason=str(reason or 'user_cancelled')[:100],
                                updated_at=self.router._now().isoformat())
                    changed = True
            if changed:
                self._save(state)
            return changed

    def is_paused_task_cancelled(self, task_id=None):
        with self.store.mutex:
            task = self._find(read_routing_state(self.path), task_id)
            return not task or task['status'] in ('cancelled', 'completed', 'exhausted')

    def _finish_claim(self, claimed, completed, failure=None, *, suspended=False):
        task_id = claimed['id']
        charges = self._charges(claimed.get('autonomy_run_id'))
        with self.store.mutex:
            state = read_routing_state(self.path)
            task = self._find(state, task_id)
            if task_id == self._claimed_task_id:
                self._claimed_task_id = None
            if not task or task['status'] != 'resuming':
                return task
            task.update(charges)
            if suspended:
                task.update(status='waiting', resume_attempts=max(0, task['resume_attempts'] - 1))
                self._save(state)
                return task
            failures = getattr(failure, 'failed_candidates', ()) if failure is not None else ()
            retry = failure is None or (getattr(failure, 'all_candidates_unavailable', False)
                                        and bool(failures) and _can_auto_resume(failures))
            task['status'] = ('completed' if completed else 'exhausted'
                              if not retry or task['resume_attempts'] >= task['max_resume_attempts'] else 'waiting')
            task['updated_at'] = self.router._now().isoformat()
            if failure is not None:
                task['failure_reason'] = _redact(str(failure))
                task['failed_candidates'] = list(failures)[:10]
            if not completed and task['status'] == 'waiting':
                task['resume_after'] = (self.router._now() + timedelta(seconds=RATE_LIMIT_COOLDOWN_BASE_SECONDS)).isoformat()
            self._save(state)
            return task

    @staticmethod
    def _linked_goal_active(continuation, goal):
        return not continuation.get('task_id') or bool(
            goal and goal['task_id'] == continuation['task_id'] and goal['status'] == 'active')

    def claim_due_paused_task(self, chat):
        """Claim a waiting paused task when cooldown expired and an authorized candidate is ready.

        Never probes any provider. Stops immediately if user cancelled, revoked authorization,
        exceeded max resume attempts, or ledger is unverified.
        """
        with self.store.mutex:
            state = read_routing_state(self.path)
            previous = next((item for item in self._records(state) if item['status'] == 'resuming'), None)
            if previous is not None:
                if previous['id'] == self._claimed_task_id:
                    return None
                previous['status'] = 'waiting'
                self._save(state)
            now_dt = self.router._now()
            goal = chat.long_tasks.read()
            task = next((item for item in self._records(state)
                         if item['status'] == 'waiting' and item.get('autonomy')
                         and self._linked_goal_active(item, goal)
                         and (not callable(getattr(chat, 'activity_enabled', None)) or chat.activity_enabled())
                         and (_parse_iso(item.get('resume_after')) or now_dt) <= now_dt), None)
            if task is None:
                return None
            if chat.user_stop.is_set():
                task['status'] = 'cancelled'
                task['cancel_reason'] = 'user_stop'
                task['updated_at'] = self.router._now().isoformat()
                self._save(state)
                return None
            if (task.get('role') == 'glance' or not _can_auto_resume(task.get('failed_candidates'))
                    or int(task.get('resume_attempts') or 0) >= int(task.get('max_resume_attempts') or DEFAULT_MAX_RESUME_ATTEMPTS)):
                task['status'] = 'exhausted'
                task['updated_at'] = now_dt.isoformat()
                self._save(state)
                return None
            if ledger_recovery.is_unverified(chat.store.root):
                return None
            role = task.get('role') or 'autonomy'
            if activity_paused(chat.cfg, role):
                return None
            candidates = self.router._candidates_for_role(chat.cfg, role)
            has_real_models = self.router._should_check_key(chat.cfg, chat.model)
            eligible_any = [c for c in candidates if (not has_real_models or c.get('key_set'))]
            if not eligible_any:
                task['status'] = 'cancelled'
                task['cancel_reason'] = 'authorization_or_key_revoked'
                task['updated_at'] = now_dt.isoformat()
                self._save(state)
                return None
            ready = [c for c in eligible_any if not self.router.candidate_health(c['id'], c['provider'], state)['in_cooldown']]
            if not ready:
                task['resume_after'] = self._earliest_resume_after(chat, role, state)
                task['updated_at'] = now_dt.isoformat()
                self._save(state)
                return None
            task['resume_attempts'] = int(task.get('resume_attempts') or 0) + 1
            task['status'] = 'resuming'
            task['updated_at'] = now_dt.isoformat()
            self._save(state)
            self._claimed_task_id = task['id']
        return {**task, **self._charges(task.get('autonomy_run_id'))}

    def resume(self, chat, task, output, runner, publish_receipt):
        task_id = task.get('id')
        if chat.user_stop.is_set() or self.is_paused_task_cancelled(task_id):
            self.cancel_paused_task('user_stop', task_id=task_id)
            return
        if not task.get('autonomy'):
            self.cancel_paused_task('manual_retry_required', task_id=task_id)
            return

        starting_task = chat.long_tasks.read()

        def suspended():
            return chat.long_tasks.user_paused(starting_task)

        if not self._linked_goal_active(task, starting_task):
            self._finish_claim(task, False, suspended=True)
            return
        text = task.get('input_text') or task.get('goal') or 'continue'
        if task.get('task_id'):
            task = {**task, 'goal': starting_task['goal']}
        send = {'persist_user': False, 'retry_of_request_id': task.get('request_id') or None,
                'paused_task_id': task_id, 'extra_context': self.resume_context(task),
                'reply_route': task.get('reply_route'), 'reply_origin': task.get('reply_origin')}
        try:
            self._resume_wake(chat, task, text, send, output, runner, suspended)
        except (TooLong, RequestFailed, UserError) as exc:
            terminal = self._finish_claim(task, False, exc, suspended=suspended() and not chat.turn.closing_wake)
            if terminal and (terminal['status'] == 'exhausted' or
                             terminal['status'] == 'cancelled' and terminal.get('cancel_reason') != 'user_stop'
                             and not chat.user_stop.is_set()):
                publish_receipt(chat, task, output, terminal=terminal)
        except BaseException:
            self._finish_claim(task, False)
            raise
        else:
            self._finish_claim(task, True, suspended=suspended() and not chat.turn.closing_wake)

    @staticmethod
    def _resume_wake(chat, task, text, send, output, runner, suspended=None):
        run_id = task.get('autonomy_run_id')
        if not run_id:
            raise UserError('这条旧续跑记录没有原自主活动编号，本次没有重放。')
        pending = getattr(chat, 'pending_approvals', None)
        grant = pending.autonomy_grant_for_wake(run_id) if pending is not None else Decimal(0)
        base_cap = task.get('autonomy_base_budget')
        run_budget = Decimal(base_cap) + grant if base_cap is not None else None
        hub = getattr(runner, 'hub', None)
        with chat.background_turn(
            run_id, on_message=output,
            background_state=getattr(hub, 'background_state', None),
            message_lock=getattr(hub, 'cond', None),
            composing_active=getattr(hub, 'is_user_composing', None),
            should_yield=lambda: bool(suspended and suspended() or runner and runner.should_yield()),
            approval=getattr(runner, '_capture_approval', None),
            run_budget=run_budget,
        ) as bg:
            try:
                with chat.budget.granted(grant):
                    answer = chat.send(text, autonomy=True, **send)
                attempts = [row for row in bg.turn.tool_summaries if row.get('path') == 'bubble_up'
                            and recorded_tool_name(row) == 'bubble_up']
                if attempts and all(row.get('state') in ('被拒绝', '出错') for row in attempts) and not bg.turn.sent_messages:
                    raise UserError('续跑尝试发送消息，但都没有送达。')
            except UserError as exc:
                if runner:
                    runner.finish_resumed_wake(run_id, bg, failure=exc)
                raise
            if runner:
                runner.finish_resumed_wake(run_id, bg, answer)

    def resume_context(self, task):
        task = {**task, **self._charges(task.get('autonomy_run_id'))}
        wake_id = task.get('autonomy_run_id')
        actions = wake_actions(self.store, self.character_id, wake_id) if wake_id else []
        if not actions:
            actions = activity_actions({'tools': task.get('completed_results')})
        return json.dumps({
            'resume_request_id': task.get('request_id') or '',
            'goal': task.get('goal') or '',
            'spent_cny': task.get('cost_cny') or '0',
            'pending_cny': task.get('pending_cny') or '0',
            'prior_tools': actions[-4:],
            'prior_tool_count': len(actions),
            'receipts': 'quest_check(action=detail, wake=true)',
            'previous_failure': task.get('failure_reason') or '',
        }, ensure_ascii=False, separators=(',', ':'))


def record_paused_task(chat, exc, *, request_id, text):
    """Persist an interrupted task when all authorized model candidates are unavailable."""
    tasks = getattr(chat, 'paused_tasks', None)
    if tasks is None or not getattr(exc, 'all_candidates_unavailable', False) or chat.user_stop.is_set():
        return None
    # A glance is about the current moment. A delayed replay is a different action.
    if chat.bg and chat.bg.is_glance:
        return None
    task = chat.long_tasks.read()
    task_id = task['task_id'] if isinstance(task, dict) and task.get('status') == 'active' else ''
    goal = task['goal'] if task_id else ''
    return tasks.save_paused_task(
        chat, role='autonomy', autonomy=True, request_id=request_id, goal=goal,
        input_text=text,
        failure_reason=str(exc), failed_candidates=getattr(exc, 'failed_candidates', ()),
        task_id=task_id,
        reply_route=chat.turn.reply_route, reply_origin=chat.turn.reply_origin,
    )
