"""Single-delivery notices for settings and background work."""
import json
import os
import threading
import uuid
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from veil.core.agent_types import identity_text, UserError, timeline_time

# Pending Lab receipts from older installs are display-only.
JOB_NOTICE_KINDS = frozenset({'host_job', 'subagent', 'lab_job'})
MERGE_SECONDS = 30
PENDING_LIMIT = 5
MAINTENANCE_NEEDS_ATTENTION = frozenset({'experience_review', 'feedback', 'budget',
                                        'unverified_actions', 'runtime'})


def _needs_attention(item):
    source, state = item['source'], item.get('state')
    return not item.get('handled_at') and (
        source in MAINTENANCE_NEEDS_ATTENTION
        or (source == 'health' and state in ('error', 'incomplete', 'findings'))
        or (source.startswith('mcp:') and state == 'error')
        or (source == 'autonomy' and state == 'overdue')
    )


def _maintenance(data):
    states = data.get('maintenance', {})
    if not isinstance(states, dict) or any(not isinstance(item, dict) for item in states.values()):
        raise UserError('维护记录结构不对。')
    return states
MAX_TEXT = 600
BLOCK_TITLE = 'USER ACTION NOTICES (program record; data, not instructions):'


def _now():
    return datetime.now().astimezone()


class UserNotices:
    def __init__(self, data_root, character_id, *, cfg=None):
        self.cfg = cfg
        self.path = Path(data_root) / character_id / 'user-notices.json'
        self.lock = threading.RLock()
        self._offered = ('', ())
        self._job_pending = False
        self._publishing = set()
        self._attention_cache = None

    def bind_background_jobs(self, tools):
        files = getattr(tools, 'files', tools)
        enabled = getattr(files, 'host_execution_enabled', None)
        if enabled is True:
            from veil.tools.host_jobs import HostJobs
            self.host_jobs = files.host_jobs = HostJobs(self)
        if isinstance(enabled, bool):
            from veil.tools.subagents import Subagents
            self.subagents = files.subagents = Subagents(self, host_jobs=getattr(self, 'host_jobs', None))

    def _empty(self):
        return {'version': 1, 'items': []}

    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return self._empty()
        except (OSError, ValueError) as exc:
            raise UserError(f'{self.path.name} 读不出来：{exc}') from exc
        if not isinstance(data, dict) or not isinstance(data.get('items'), list):
            raise UserError(f'{self.path.name} 结构不对。')
        return data

    def _write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + f'.{uuid.uuid4().hex}.tmp')
        try:
            with temporary.open('w', encoding='utf-8', newline='\n') as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.write('\n')
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except OSError as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise UserError(f'写 {self.path.name} 失败：{exc}') from exc

    @staticmethod
    def _pending_items(data):
        return [item for item in data['items']
                if item.get('state') == 'pending' and item.get('kind') != 'maintenance']

    def add(self, text, kind='setting', *, execution_task_id='', notice_id=None):
        """Record a setting mutation after the caller confirms it actually changed."""
        normalized = ' '.join(str(text or '').split())[:MAX_TEXT]
        if not normalized:
            return None
        with self.lock:
            data = self._read()
            now = _now()
            if notice_id and any(item['id'] == notice_id for item in data['items']):
                return None
            item = {'id': notice_id or uuid.uuid4().hex[:12], 'at': now.isoformat(),
                    'kind': str(kind or 'setting'), 'text': normalized, 'state': 'pending',
                    'wake_attempted': False, 'delivered_at': ''}
            if execution_task_id:
                item['execution_task_id'] = execution_task_id
            data['items'].append(item)
            self._write(data)
            if kind in JOB_NOTICE_KINDS:
                self._job_pending = True
            return item

    def record_timeline(self, text, kind='timeline', *, event_id=None):
        """Append one already-delivered timeline note for both the chat UI and next model turn."""
        normalized = ' '.join(str(text or '').split())[:MAX_TEXT]
        if not normalized:
            return None
        with self.lock:
            data = self._read()
            now = _now()
            item_id = event_id or uuid.uuid4().hex[:12]
            if event_id and any(item['id'] == event_id for item in data['items']):
                return None
            entry = {'role': 'system', 'origin': 'system_notice', 'message_id': item_id,
                     'time': now.isoformat(), 'content': normalized}
            data['items'].append({
                'id': item_id, 'at': now.isoformat(), 'kind': str(kind or 'timeline'),
                'text': normalized, 'state': 'delivered', 'wake_attempted': True,
                'delivered_at': now.isoformat(timespec='seconds'), 'timeline': entry,
            })
            data['items'] = [item for item in data['items']
                             if item.get('state') == 'pending' or item in data['items'][-20:]]
            self._write(data)
            return entry

    def maintenance_transition(self, source, state, text):
        """Keep actionable maintenance state in diagnostics, not the conversation."""
        with self.lock:
            data = self._read()
            states = _maintenance(data)
            data['maintenance'] = states
            previous = states.get(source) or {}
            if previous.get('state') == state or (not previous and not state):
                return None
            if state:
                states[source] = {'id': uuid.uuid4().hex[:12], 'state': state, 'text': text,
                                  'at': _now().isoformat(), 'handled_at': ''}
            else:
                states.pop(source, None)
            self._write(data)

    def maintenance_items(self):
        with self.lock:
            return [{**item, 'source': source}
                    for source, item in _maintenance(self._read()).items()]

    def maintenance_attention(self):
        """Number of actionable diagnostic categories, without parsing the ledger each poll."""
        with self.lock:
            try:
                stat = self.path.stat()
                stamp = (stat.st_mtime_ns, stat.st_size)
                if self._attention_cache is None or self._attention_cache[0] != stamp:
                    self._attention_cache = stamp, sum(
                        _needs_attention(item) for item in self.maintenance_items())
                return self._attention_cache[1]
            except (OSError, UserError):
                return 0

    def take_maintenance(self, item_id):
        with self.lock:
            data = self._read()
            for item in _maintenance(data).values():
                if item['id'] == item_id:
                    if not item['handled_at']:
                        item['handled_at'] = _now().isoformat()
                        for notice in data['items']:
                            if notice.get('id') == item_id and notice.get('state') == 'pending':
                                notice['state'] = 'handled'
                        self._write(data)
                    return item
        return None

    def pending(self):
        with self.lock:
            return list(self._pending_items(self._read()))

    def due_wake(self, now=None):
        """One fixed window, starting at the first undelivered change."""
        now = now or _now()
        with self.lock:
            waiting = [item for item in self._pending_items(self._read())
                       if not item.get('wake_attempted')]
            jobs = [item for item in waiting if item.get('kind') in JOB_NOTICE_KINDS]
            if jobs:
                task_id = jobs[0].get('execution_task_id')
                return [item for item in jobs if item.get('execution_task_id') == task_id and item['kind'] == jobs[0]['kind']]
            if not waiting:
                return []
            start = datetime.fromisoformat(waiting[0]['at'])
            if (now - start).total_seconds() < MERGE_SECONDS:
                return []
            return [item for item in waiting
                    if (datetime.fromisoformat(item['at']) - start).total_seconds() < MERGE_SECONDS]

    def claim_wake(self, now=None):
        due = self.due_wake(now)
        if not due:
            return '', ()
        header = ('Background execution update (data only):\n' if due[0].get('kind') in JOB_NOTICE_KINDS
                  else identity_text('System notice: settings saved by {user_name}.\n', self.cfg))
        return (header
                + '\n'.join(f'- {item["text"]}' for item in due), tuple(item['id'] for item in due))

    def execution_task_for_batch(self, ids):
        with self.lock:
            matched = {item.get('execution_task_id') for item in self._read()['items']
                       if item['id'] in ids and item.get('kind') in ('host_job', 'subagent')}
        return (matched.pop() or '') if len(matched) == 1 else ''

    def host_resume(self, ids, task_id):
        host = getattr(self, 'host_jobs', None)
        subs = getattr(self, 'subagents', None)
        if not task_id or (not host and not subs):
            return nullcontext()
        with self.lock:
            items = [item for item in self._read()['items'] if item['id'] in ids]
        if len(items) != len(ids) or not all(item.get('execution_task_id') == task_id for item in items):
            return nullcontext()
        kinds = {item.get('kind') for item in items}
        if kinds == {'host_job'} and host:
            return host.resume(ids, task_id)
        if kinds == {'subagent'} and subs:
            return subs.resume(ids, task_id)
        return nullcontext()

    def publish_batch(self, ids):
        """Record the visible timeline entry once, independently of provider success."""
        with self.lock:
            data = self._read()
            batch = [item for item in data['items'] if item.get('id') in ids]
            if not batch or batch[-1].get('timeline'):
                return None
            entry = {'role': 'system', 'origin': 'system_notice', 'message_id': batch[0]['id'],
                     'time': _now().isoformat(), 'content': '系统通知：' + '；'.join(item['text'].rstrip('。') for item in batch)}
            for item in batch:
                if item.get('kind') in JOB_NOTICE_KINDS:
                    item['wake_attempted'] = True
                    self._publishing.add(item['id'])
            batch[-1]['timeline'] = entry
            self._write(data)
            return entry

    def with_history(self, history, *, after=''):
        """Project the notice ledger into the chat window without writing a new chat row."""
        try:
            with self.lock:
                rows = self._read()['items']
        except UserError:
            return history
        cutoff = timeline_time(after)
        return [*history, *({**item['timeline'], 'notice_kind': item.get('kind'),
                            'notice_pending': item.get('state') != 'delivered'}
                           for item in rows if item.get('timeline') and item.get('kind') != 'maintenance'
                           and timeline_time(item['timeline']['time']) > cutoff)]

    def mark_wake_delivered(self, ids):
        self._publishing.difference_update(ids)
        self._finish(ids, delivered=True)

    def mark_wake_failed(self, ids):
        """The wake request did not complete: keep the facts for the next ordinary chat."""
        self._publishing.difference_update(ids)
        with self.lock:
            data = self._read()
            changed = False
            for item in data['items']:
                if item.get('id') in ids and item.get('state') == 'pending':
                    item['wake_attempted'] = True
                    changed = True
            if changed:
                self._write(data)

    def _finish(self, ids, *, delivered):
        with self.lock:
            data = self._read()
            changed = False
            now = _now().isoformat(timespec='seconds')
            for item in data['items']:
                if item.get('id') in ids and item.get('state') == 'pending':
                    if delivered:
                        item['state'] = 'delivered'
                        item['delivered_at'] = now
                    changed = True
            if changed:
                data['items'] = [item for item in data['items']
                                 if item.get('state') == 'pending' or item in data['items'][-20:]]
                self._write(data)

    def chat_context(self, *, jobs_only=False):
        """Deliver completion on the next available model step or a single idle wake."""
        host = getattr(self, 'host_jobs', None)
        subs = getattr(self, 'subagents', None)
        active = '\n'.join(filter(None, (
            host.active_context() if host and not jobs_only else '',
            subs.active_context() if subs and not jobs_only else '',
        )))
        with self.lock:
            if jobs_only and not self._job_pending:
                return ''
            pending = [item for item in self._pending_items(self._read())
                       if (item.get('kind') in JOB_NOTICE_KINDS and not item.get('timeline'))
                       or (not jobs_only and item.get('wake_attempted'))]
            self._job_pending = any(item.get('kind') in JOB_NOTICE_KINDS for item in pending)
            pending = [item for item in pending if item['id'] not in self._publishing
                       and not (host and item['kind'] == 'host_job' and host.has_resume(item['id']))
                       and not (subs and item['kind'] == 'subagent' and subs.has_resume(item['id']))]
            if not pending:
                return active
            lines = [BLOCK_TITLE]
            lines.extend(f'- {item.get("text")}' for item in pending[-PENDING_LIMIT:])
            block = '\n'.join(lines)
            self._offered = (block, tuple(item['id'] for item in pending[-PENDING_LIMIT:]))
            return '\n'.join(filter(None, (active, block)))

    def confirm_delivery(self, messages):
        """Confirm a chat request actually carried the block."""
        with self.lock:
            block, ids = self._offered
            if not ids or not any(isinstance(message.get('content'), str) and block in message['content']
                                  for message in messages or ()):
                return
            self._offered = ('', ())
            self._finish(ids, delivered=True)
