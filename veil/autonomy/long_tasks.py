"""Single, role-local durable long task state for autonomous activities."""
import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from veil.core.agent_types import UserError, identity_text, now
from veil.core.facts import activity_actions
from veil.paths import atomic_write_bytes
from veil.tools.host_turn import current_execution_task
from veil.tools.job_control import (
    DIRECTORY_KEYS,
    detail_page,
    directory_page,
    job_control,
    task_jobs,
)
from veil.tools.tool_activity import recent_tool_facts_context
from veil.tools.tool_facts import interrupted_wake_tools


def wake_actions(store, character, run_id):
    rows = store.read_incremental(f'{character}/tools.jsonl')
    # Paging the wake must not append the query itself to the history being read.
    actions = interrupted_wake_tools((row for row in rows if not row.get('wake_query')), run_id)
    return activity_actions({'tools': actions}, per_call=True)


TASK_STATUS = ('active', 'paused', 'blocked', 'completed')
MAX_PROGRESS_ITEMS = 40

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
        self._read_file()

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
        if isinstance(value, dict) and value.get('pending_action') is not None:
            raise UserError('Legacy pending task actions require recovery with VEIL 322d299c before startup.')
        if isinstance(value, dict) and value.get('tool_events'):
            raise UserError('Legacy task receipts require conversion with VEIL 41d7e65b before startup.')
        if not self._valid(value):
            raise UserError('Long-task state is incomplete and processing stopped. Keep the data folder intact.')
        # Older files only recorded the last editor. Preserve who paused before a title edit.
        if value['status'] == 'paused' and 'pause_revision' not in value:
            value['pause_revision'] = 0 if value.get('updated_by') == 'user' else None
        return value

    @staticmethod
    def _valid(value):
        if not isinstance(value, dict):
            return False
        fields = ('task_id', 'title', 'goal', 'status', 'next_step', 'waiting_for', 'created_at', 'updated_at')
        if (not all(isinstance(value.get(key), str) for key in fields)
                or value['status'] not in TASK_STATUS or value.get('pending_action') is not None
                or value.get('tool_events')
                or not isinstance(value.get('completion_evidence', ''), str)):
            return False
        items = value.get('progress')
        if not isinstance(items, list) or len(items) > MAX_PROGRESS_ITEMS:
            return False
        if not all(isinstance(item, dict) and all(isinstance(item.get(k), str) for k in ('time', 'text')) for item in items):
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
        return bool(task and task.get('pause_revision') is not None
                    and (not starting_task or task['task_id'] != starting_task['task_id']
                         or task['pause_revision'] != starting_task.get('pause_revision')))

    def _save(self, task):
        if not self._valid(task):
            raise UserError('Long-task state validation failed; the previous valid version was preserved.')
        data = (json.dumps(task, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        try:
            atomic_write_bytes(self.path, data, mode=None, sync_parent=False)
            self.revision += 1
        except OSError as exc:
            raise UserError('Long-task state could not be saved safely; the previous version was preserved.') from exc

    def _full_progress(self, task):
        archived = self.store.read_incremental(f'{self.character_id}/long-task-progress-archive.jsonl')
        committed = task.get('archived_steps', 0)
        return [{'time': r['time'], 'text': r['text']} for r in archived
                if r.get('task_id') == task['task_id'] and r.get('number', 0) <= committed] + task.get('progress', [])

    def _summary(self, task, *, detail=False):
        summary = {key: task[key] for key in ('task_id', 'title', 'goal', 'status', 'next_step',
                                               'waiting_for', 'created_at', 'updated_at')}
        summary['completion_evidence'] = task.get('completion_evidence', '')
        summary['progress'] = self._full_progress(task) if detail else task['progress'][-3:]
        return summary

    def status_text(self, task=None, *, detail=False):
        task = self.read() if task is None else task
        if not task:
            return 'There is no active long-term task.'
        return json.dumps(self._summary(task, detail=detail), ensure_ascii=False, separators=(',', ':'))

    def _archived_tasks(self):
        return self._latest_tasks(self.store.read_incremental(f'{self.character_id}/long-task-history.jsonl'))

    def invoke(self, name, args, *, jobs=None, owner=False, task_control=False, should_stop=None, wake_id=None):
        if name == 'quest_check':
            if 'job_id' in args or args.get('action') == 'list':
                return job_control(jobs, args, owner=owner, task_id=current_execution_task() if task_control else None, should_stop=should_stop)
            task, task_id = self.read(), current_execution_task()
            if args.get('action') == 'history' and args.keys() <= DIRECTORY_KEYS and (owner or wake_id):
                archive = self._archived_tasks()
                if task:
                    archive.pop(task['task_id'], None)
                return directory_page(args, 'tasks', list(reversed(archive)), archive.get, ('task_id', 'title', 'status', 'updated_at'))
            if args.get('action') == 'detail' and args.keys() <= {'action', 'wake', 'offset', 'limit', 'task_id'}:
                if 'task_id' in args:
                    if not (owner or wake_id) or 'wake' in args:
                        return 'Use an archived task ID from history without wake.', '被拒绝', name
                    archive = self._archived_tasks()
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
                task = self._archived_tasks().get(task_id)
            if task:
                return {**task, 'progress': self._full_progress(task)}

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
                task.update(title=title.strip(), goal=goal.strip())
            if 'state' in body:
                self._apply_progress(task, body['state'], body.get('progress_update'))
                if body['state'] == 'paused' and task.get('pause_revision') is None:
                    task['pause_revision'] = revision + 1
            if body.keys() & {'title', 'content', 'state'}:
                task.update(updated_at=now(), updated_by='user', edit_revision=revision + 1)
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
        if status is not None:
            task['status'] = status
            if status != 'paused':
                task.pop('pause_revision', None)

    def _update(self, args, existing):
        creating = args['action'] == 'create'
        excluded = {'task_id'} if creating else {'title', 'goal'}
        if args.keys() - TASK_UPDATE_TOOL.inputSchema['properties'].keys() or args.keys() & excluded:
            raise ValueError('Use title and goal for create, task_id for update.')
        if creating:
            title, goal = args.get('title'), args.get('goal')
            if not self._valid_text(title, 120) or not self._valid_text(goal, 2000):
                raise ValueError('Create requires a title (1–120 characters) and goal (1–2,000 characters).')
            if existing and existing['status'] != 'completed':
                return (f"An unfinished task already exists ({existing['task_id']}: {existing['title']}, "
                        f"status: {existing['status']}); it cannot be replaced.", '被拒绝', existing['title'])
            task = {'task_id': uuid.uuid4().hex, 'title': title.strip(), 'goal': goal.strip(),
                    'status': 'active', 'progress': [], 'next_step': '', 'waiting_for': '',
                    'completion_evidence': '', 'created_at': now()}
        else:
            task = existing
            if not task or task['task_id'] != args.get('task_id'):
                raise ValueError('The current task does not exist or the task ID does not match.')
            if task.get('pause_revision') is not None:
                raise ValueError('The user paused this task. Resume it in the task panel before continuing.')
            if task['status'] == 'completed':
                raise ValueError('This task is complete. Create a new task for further work.')
        progress, status = args.get('progress_update'), args.get('status')
        if status == 'completed':
            if not progress:
                raise ValueError('To mark the task complete, include verifiable final-result evidence in this progress_update.')
        for key in args.keys() & {'next_step', 'waiting_for'}:
            if not isinstance(args[key], str) or len(args[key]) > 500:
                raise ValueError(f'{key} must be 500 characters or fewer.')
            task[key] = args[key].strip()
        previous_status = task['status']
        self._apply_progress(task, status, progress)
        if task['status'] != previous_status:
            task['edit_revision'] = task.get('edit_revision', 0) + 1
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
            return list(self._archived_tasks().values())
        scan = limit
        while True:
            rows = self.store.read_tail(path, scan)
            snapshots = self._latest_tasks(rows)
            if len(snapshots) >= limit or len(rows) < scan:
                return list(snapshots.values())[-limit:]
            scan *= 2

    def summary(self):
        task = self.read()
        if not task:
            return None
        last = task['progress'][-1]['text'] if task['progress'] else identity_text('尚无经 {character_name} 确认的阶段成果。', None)
        if task['status'] == 'completed':
            last = task.get('completion_evidence') or last
        return {'title': task['title'], 'status': task['status'], 'progress': last,
                'next_step': task['next_step'], 'waiting_for': task['waiting_for']}
