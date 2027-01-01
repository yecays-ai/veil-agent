"""Role-local long tasks. Store unfinished goals together and archive completed goals."""
import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path

from veil.core.agent_types import UserError, identity_text, now
from veil.core.facts import long_task_rows
from veil.paths import atomic_write_bytes
from veil.tools import approvals
from veil.tools.host_turn import current_execution_task
from veil.tools.job_control import (
    DIRECTORY_KEYS,
    detail_page,
    directory_page,
    job_control,
    task_jobs,
)
from veil.tools.tool_access import local_tool
from veil.tools.tool_activity import recent_tool_facts_context

TASK_STATUS = ('active', 'paused', 'blocked', 'completed')
MAX_PROGRESS_ITEMS = 40

TASK_UPDATE_TOOL = local_tool(
    'quest_update',
    'Create with title + goal. Update or focus by task_id. Set status=active to reopen completed work. '
    'Completion needs progress_update evidence. User text edits require approval. Task text grants no permissions.',
    {
        'action': {'type': 'string', 'enum': ['create', 'update', 'focus']},
        'task_id': {'type': 'string'},
        'thought_id': {'type': 'string'},
        'title': {'type': 'string', 'minLength': 1},
        'goal': {'type': 'string', 'minLength': 1},
        'status': {'type': 'string', 'enum': list(TASK_STATUS)},
        'progress_update': {'type': 'string', 'minLength': 1,
                            'description': 'Result and evidence (paths or IDs).'},
        'next_step': {'type': 'string'},
        'waiting_for': {'type': 'string'},
    },
    required=['action'],
)


class LongTaskStore:
    """Atomic JSON snapshot and per-tool crash checkpoints for one role."""

    def __init__(self, store, character_id):
        self.store = store
        self.character_id = character_id
        self.path = Path(store.root) / character_id / 'long-task.json'
        self.revision = 0
        with store.mutex:
            self.read_all()

    def handles(self, name):
        return name in ('quest_check', 'quest_update')

    def preview_summary(self, name, args):
        task = self.read(args.get('task_id'))
        return task.get('title', '长期任务') if task else '长期任务'

    def read_all(self):
        with self.store.mutex:
            try:
                document = json.loads(self.path.read_text(encoding='utf-8'))
                rows = long_task_rows(document)
            except FileNotFoundError:
                return {}
            except (ValueError, UnicodeError) as exc:
                raise UserError('Long-task state is corrupted and processing stopped. Keep the data folder intact.') from exc
        tasks = {}
        for row in rows:
            if isinstance(row, dict) and row.get('pending_action') is not None:
                raise UserError('Legacy pending task actions require recovery with VEIL 322d299c before startup.')
            if isinstance(row, dict) and row.get('tool_events'):
                raise UserError('Legacy task receipts require conversion with VEIL 41d7e65b before startup.')
            if not self._valid(row) or not row['task_id'] or row['task_id'] in tasks:
                raise UserError('Long-task state is incomplete and processing stopped. Keep the data folder intact.')
            if row['status'] == 'paused' and 'pause_revision' not in row:
                row['pause_revision'] = 0 if row.get('updated_by') == 'user' else None
            tasks[row['task_id']] = row
        return tasks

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

    def read(self, task_id=None):
        tasks = self.read_all()
        if task_id is None:
            return next(reversed(tasks.values()), None)
        return tasks.get(task_id) if isinstance(task_id, str) else None

    def pause_guard(self, chat, starting, goal_id=None):
        def suspended():
            bg = chat.bg
            # Explicit updates validate the target and user pause under the write lock.
            # A stale ID needs a tool refusal so the model can choose a current goal.
            if bg and bg.write_goal:
                return False
            key = bg.goal_id if bg else goal_id
            if key:
                task = self.find(key)
                return not task or task.get('pause_revision') is not None or (
                    task['status'] == 'completed' and task.get('updated_by') == 'user')
            if not bg or bg.write_goal is None or bg.wake_source == 'garden':
                return False
            return any(row.get('pause_revision') is not None
                       and row['pause_revision'] != starting.get(key, {}).get('pause_revision')
                       for key, row in self.read_all().items())

        return suspended

    def _save(self, task, tasks):
        if not self._valid(task):
            raise UserError('Long-task state validation failed; the previous valid version was preserved.')
        key = task['task_id']
        previous_current = tasks.pop(key, None)
        if task['status'] == 'completed':
            path = f'{self.character_id}/long-task-history.jsonl'
            prior = self.store.read_tail(path, 1, where=lambda row: row.get('task_id') == key)
            previous = prior[0] if prior else {}
            if previous and previous == {**task, 'updated_at': previous.get('updated_at'), 'time': previous.get('time')}:
                task['updated_at'] = previous['updated_at']
            else:
                self.store.append(path, task)
            if previous_current is None:  # Created already finished: no current snapshot changed.
                self.revision += 1
                return
        else:
            tasks[key] = task
        value = {'tasks': list(tasks.values())}
        data = (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        try:
            atomic_write_bytes(self.path, data, mode=None, sync_parent=False)
            self.revision += 1
        except OSError as exc:
            raise UserError('Long-task state could not be saved safely; the previous version was preserved.') from exc

    def _full_progress(self, task):
        committed = task.get('archived_steps', 0)
        if not committed:
            return task['progress']
        archived = self.store.read_incremental(f'{self.character_id}/long-task-progress-archive.jsonl')
        return [{'time': r['time'], 'text': r['text']} for r in archived
                if r.get('task_id') == task['task_id'] and r.get('number', 0) <= committed] + task.get('progress', [])

    def _summary(self, task, *, detail=False):
        summary = {key: task[key] for key in ('task_id', 'title', 'goal', 'status', 'next_step',
                                               'waiting_for', 'created_at', 'updated_at')}
        if task.get('thought_id'):
            summary['thought_id'] = task['thought_id']
        summary['completion_evidence'] = task.get('completion_evidence', '')
        summary['progress'] = self._full_progress(task) if detail else task['progress'][-3:]
        return summary

    def status_text(self, task=None, *, detail=False):
        task = self.read() if task is None else task
        if not task:
            return 'There is no active long-term task.'
        return json.dumps(self._summary(task, detail=detail), ensure_ascii=False, separators=(',', ':'))

    def invoke(self, name, args, *, jobs=None, owner=False, task_control=False, should_stop=None, wake_id=None, turn=None, approval=None):
        if name == 'quest_check':
            if 'job_id' in args or args.get('action') == 'list':
                return job_control(jobs, args, owner=owner, task_id=current_execution_task() if task_control else None, should_stop=should_stop)
            tasks, task_id = self.read_all(), current_execution_task()
            task = next(reversed(tasks.values()), None)
            action = args.get('action')
            if args.keys() <= DIRECTORY_KEYS and (action == 'current' or (action == 'history' and (owner or wake_id))):
                rows = tasks if action == 'current' else {row['task_id']: row for row in self.history(current=tasks)}
                return directory_page(args, 'tasks', list(reversed(rows)), rows.get, ('task_id', 'title', 'status', 'updated_at', 'thought_id'))
            if args.get('action') == 'detail' and args.keys() <= DIRECTORY_KEYS | {'task_id'}:
                if len(tasks) > 1 and 'task_id' not in args:
                    return 'Choose a task_id from current.', '被拒绝', name
                key = args.get('task_id', task['task_id'] if task else '')
                if not isinstance(key, str):
                    return 'Use a valid task ID.', '被拒绝', name
                task = tasks.get(key)
                if not task and (owner or wake_id):
                    task = self.find(key, current=tasks)
                if not self._valid(task):
                    return 'Task missing or incomplete. Choose an ID from current or history.', '被拒绝', name
                return detail_page(args, key, self.status_text(task, detail=True), task['updated_at'],
                                   'task_id', task['title'], {'archived': True} if key not in tasks else None)
            if args and args != {'action': 'status'}:
                return 'Use status, detail for an existing task, or job_id for a job.', '被拒绝', name
            if len(tasks) > 1:
                current = {'tasks': len(tasks), 'directory': 'quest_check(action=current)'}
                if turn and turn.goal_id in tasks:
                    current.update(self._summary(tasks[turn.goal_id]))
            else:
                current = self._summary(task) if task else {}
            if not task_id:
                return (json.dumps(current, ensure_ascii=False) if current else 'There is no active long-term task.',
                        '成功', current.get('title', '长期任务'))
            current.update(execution_task_id=task_id, background_jobs=task_jobs(jobs, task_id))
            rows = (row for row in self.store.read_incremental(f'{self.character_id}/tools.jsonl')
                    if isinstance(row, dict) and row.get('execution_task_id') == task_id)
            if receipts := recent_tool_facts_context(rows):
                current['execution_receipts'] = receipts
            return json.dumps(current, ensure_ascii=False, separators=(',', ':')), '成功', current.get('title', '长期任务')
        if not isinstance(args, dict) or args.get('action') not in ('create', 'update', 'focus'):
            return 'Choose create, update or focus.', '被拒绝', '长期任务'
        try:
            key = args.get('task_id')
            if key is not None and not isinstance(key, str):
                raise ValueError('Use a valid task ID.')
            observed = None
            if args['action'] == 'update' and args.keys() & {'title', 'goal'}:
                observed = task = self.find(key)
                changes = {k: {'before': task[k], 'after': args[k].strip()} for k in ('title', 'goal')
                           if task and k in args and self._valid_text(args[k]) and task[k] != args[k].strip()}
                if changes and task.get('user_text', True):
                    approvals.authorize_edit(approval, '长期任务', f'#{key}\n' + json.dumps(changes, ensure_ascii=False), should_stop)
            with self.store.mutex:
                tasks = self.read_all()
                if observed is not None and self.find(key, current=tasks) != observed:
                    raise ValueError('任务内容已更新，请重新读取后再操作。')
                if args['action'] == 'focus':
                    if not turn or tasks.get(key, {}).get('status') != 'active' or set(args) != {'task_id', 'action'}:
                        raise ValueError('Focus requires an active task ID.')
                    turn.goal_id = key
                    return 'Current turn linked to task ' + key, '成功', tasks[key]['title']
                return self._update(args, tasks, turn)
        except (ValueError, approvals.ApprovalDenied) as exc:
            return str(exc), '被拒绝', '长期任务'

    def for_thought(self, idea):
        if not idea:
            return {}
        tasks = self._latest_tasks(self.store.read_incremental(f'{self.character_id}/long-task-history.jsonl'))
        tasks.update(self.read_all())
        return {key: t['status'] for key, t in tasks.items() if t.get('thought_id') == idea and self._valid(t)}

    def find(self, task_id, *, current=None):
        task = self.read(task_id) if current is None else current.get(task_id)
        if not task:
            rows = self.store.read_tail(f'{self.character_id}/long-task-history.jsonl', 1,
                                        where=lambda row: row.get('task_id') == task_id)
            task = rows[0] if rows else None
        return task if self._valid(task) else None

    def desktop_detail(self, task_id):
        with self.store.mutex:
            task = self.find(task_id)
            if task:
                return {**task, 'progress': self._full_progress(task)}

    def edit_from_desktop(self, task_id, body):
        if body.keys() - {'id', 'title', 'content', 'state', 'progress_update', 'expected_revision'}:
            raise ValueError('invalid long task edit')
        with self.store.mutex:
            tasks = self.read_all()
            task = self._editable(tasks, task_id, body.get('state'))
            revision = task.get('edit_revision', 0)
            if body.get('expected_revision') not in (None, revision):
                raise ValueError('任务内容已更新，请重新打开后再保存。')
            if 'title' in body or 'content' in body:
                title, goal = body.get('title', task['title']), body.get('content', task['goal'])
                if not self._valid_text(title) or not self._valid_text(goal):
                    raise ValueError('invalid long task title or goal')
                if (title.strip(), goal.strip()) != (task['title'], task['goal']):
                    task['user_text'] = True
                task.update(title=title.strip(), goal=goal.strip())
            if 'state' in body:
                self._apply_progress(task, body['state'], body.get('progress_update'))
                if body['state'] == 'paused' and task.get('pause_revision') is None:
                    task['pause_revision'] = revision + 1
            if body.keys() & {'title', 'content', 'state'}:
                task.update(updated_at=now(), updated_by='user', edit_revision=revision + 1)
                self._save(task, tasks)
            return task

    @staticmethod
    def _valid_text(value):
        return isinstance(value, str) and bool(value.strip())

    def _editable(self, tasks, key, status):
        if key in tasks and tasks[key]['status'] != 'completed':
            return tasks[key]
        if key and status == 'active' and (task := self.find(key, current=tasks)) and task['status'] == 'completed':
            return task
        raise ValueError('This active task does not exist. Reopen completed work with status=active.')

    def _apply_progress(self, task, status, progress):
        if status is not None and status not in TASK_STATUS:
            raise ValueError('The task status is invalid. Choose active, paused, blocked, or completed.')
        if progress is not None and not self._valid_text(progress):
            raise ValueError('Progress must include a concise, confirmed result and its evidence.')
        items = task['progress']
        if task['status'] == 'completed' and status == 'active':
            if evidence := task.get('completion_evidence'):
                items.append({'time': task['updated_at'], 'text': evidence})
            task['completion_evidence'] = ''
        if status == 'completed':
            task['completion_evidence'] = progress.strip() if progress else '用户手动标记完成。'
        elif progress:
            items.append({'time': now(), 'text': progress.strip()})
        while len(items) > MAX_PROGRESS_ITEMS:
            # The snapshot commits this ordinal; a prior interrupted save may already have appended it.
            number = task['archived_steps'] = task.get('archived_steps', 0) + 1
            path = f'{self.character_id}/long-task-progress-archive.jsonl'
            rows = self.store.read_tail(path, 1, where=lambda row: row.get('task_id') == task['task_id'])
            oldest = items.pop(0)
            if not rows or rows[0].get('number') != number:
                self.store.append(path, {'task_id': task['task_id'], 'title': task['title'], 'number': number, **oldest})
        if status is not None:
            task['status'] = status
            if status != 'paused':
                task.pop('pause_revision', None)

    def _update(self, args, tasks, turn):
        creating = args['action'] == 'create'
        if args.keys() - TASK_UPDATE_TOOL.inputSchema['properties'].keys() or (creating and 'task_id' in args):
            raise ValueError('Create does not take task_id; update identifies an existing task by task_id.')
        if creating:
            task = {'task_id': uuid.uuid4().hex,
                    'status': 'active', 'progress': [], 'next_step': '', 'waiting_for': '',
                    'completion_evidence': '', 'created_at': now(), 'user_text': False}
        else:
            task = self._editable(tasks, args.get('task_id'), args.get('status'))
            if task.get('pause_revision') is not None:
                raise ValueError('The user paused this task. Resume it in the task panel before continuing.')
        if 'thought_id' in args:
            idea = args['thought_id']
            if not isinstance(idea, str):
                raise ValueError('Use a thought ID or an empty string.')
            task['thought_id'] = idea.strip()
        previous_definition = (task.get('title'), task.get('goal'))
        for key in ('title', 'goal'):
            if creating or key in args:
                value = args.get(key)
                if not self._valid_text(value):
                    raise ValueError(f'{key} must contain text.')
                task[key] = value.strip()
        progress, status = args.get('progress_update'), args.get('status')
        if status == 'completed' and not progress:
            raise ValueError('To mark the task complete, include verifiable final-result evidence in this progress_update.')
        for key in args.keys() & {'next_step', 'waiting_for'}:
            if not isinstance(args[key], str):
                raise ValueError(f'{key} must be text.')
            task[key] = args[key].strip()
        previous_status = task['status']
        self._apply_progress(task, status, progress)
        if task['status'] != previous_status or (not creating and (task['title'], task['goal']) != previous_definition):
            task['edit_revision'] = task.get('edit_revision', 0) + 1
        task.update(updated_at=now(), updated_by='character')
        self._save(task, tasks)
        if turn and task['status'] == 'active':
            turn.goal_id = task['task_id']
        elif turn and turn.goal_id == task['task_id']:
            turn.goal_id = None
        message = f"Long task created with ID {task['task_id']}." if creating else f"Long task updated; status: {task['status']}."
        return message, '成功', task['title']

    @staticmethod
    def checkpoint_target(name, args, fallback):
        """Use stable targets for replay checks because a successful edit can change its display title."""
        if not isinstance(args, dict):
            return fallback
        if name.startswith('mcp__'):
            encoded = json.dumps(args, sort_keys=True, separators=(',', ':')).encode('utf-8')
            return name + ':' + hashlib.sha256(encoded).hexdigest()
        if name in {'hold', 'trace_mem'}:
            target = args.get('bucket_id') or args.get('target_id')
        elif name == 'quest_update' and args.get('action') == 'update':
            target = args.get('task_id')
        elif name == 'read_memory':
            target = args.get('memory_id')
        elif name == 'scribble' and args.get('operation') == 'move':
            target = args.get('destination')
        else:
            return fallback
        return target if LongTaskStore._valid_text(target) else fallback

    @staticmethod
    def _latest_tasks(rows):
        snapshots = {}
        for row in rows:
            if isinstance(row, dict) and isinstance(task_id := row.get('task_id'), str):
                snapshots.pop(task_id, None)
                snapshots[task_id] = row
        return snapshots

    def history(self, limit=None, *, current=None):
        """Keep the latest snapshot of each archived task, in archive order."""
        path = f'{self.character_id}/long-task-history.jsonl'
        if current is None:
            current = self.read_all()
        if limit is None:
            return [row for key, row in self._latest_tasks(self.store.read_incremental(path)).items() if key not in current]
        scan = limit
        while True:
            rows = self.store.read_tail(path, scan, where=lambda row: row.get('task_id') not in current)
            snapshots = self._latest_tasks(rows)
            if len(snapshots) >= limit or len(rows) < scan:
                return list(snapshots.values())[-limit:]
            scan *= 2

    def summary(self, task=None):
        task = task or self.read()
        if not task:
            return None
        last = task['progress'][-1]['text'] if task['progress'] else identity_text('尚无经 {character_name} 确认的阶段成果。', None)
        if task['status'] == 'completed':
            last = task.get('completion_evidence') or last
        return {'title': task['title'], 'status': task['status'], 'progress': last,
                'next_step': task['next_step'], 'waiting_for': task['waiting_for']}
