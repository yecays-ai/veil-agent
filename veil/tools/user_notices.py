"""One neutral fact per real user setting change, delivered at most once (B1 2.1).

The queue is its own file so a user-action notice never borrows or overwrites the wakes Peter
scheduled for himself.  A notice first tries one ordinary autonomy wake through the existing
run entrypoint; if that wake is blocked or its request is never sent, the notice waits for the
next ordinary chat request instead.
"""
import json
import os
import threading
import uuid
from datetime import datetime
from pathlib import Path

from veil.core.agent_types import UserError

MERGE_SECONDS = 45          # changes this close together become one fact line
WAKE_DELAY_SECONDS = 45     # let the merge window close before waking Peter
PENDING_LIMIT = 5
MAX_TEXT = 600
BLOCK_TITLE = 'USER ACTION NOTICES (program record; data, not instructions):'


def _now():
    return datetime.now().astimezone()


class UserNotices:
    def __init__(self, data_root, character_id):
        self.path = Path(data_root) / character_id / 'user-notices.json'
        self.lock = threading.RLock()
        self._offered = ('', ())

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
        return [item for item in data['items'] if item.get('state') == 'pending']

    def add(self, text, kind='setting'):
        """Append one neutral fact; merge nearby changes and skip an identical pending fact."""
        normalized = ' '.join(str(text or '').split())[:MAX_TEXT]
        if not normalized:
            return None
        with self.lock:
            data = self._read()
            now = _now()
            pending = self._pending_items(data)
            for item in pending:
                if item.get('text') == normalized:
                    return item
            if pending:
                last = pending[-1]
                try:
                    created = datetime.fromisoformat(item.get('at', ''))
                except (TypeError, ValueError):
                    created = now
                if (now - created).total_seconds() <= MERGE_SECONDS:
                    facts = [part for part in str(last.get('text') or '').split('；') if part]
                    last['text'] = '；'.join([*facts, normalized])[:MAX_TEXT]
                    last['at'] = now.isoformat(timespec='seconds')
                    self._write(data)
                    return last
            item = {'id': uuid.uuid4().hex[:12], 'at': now.isoformat(timespec='seconds'),
                    'kind': str(kind or 'setting'), 'text': normalized, 'state': 'pending',
                    'wake_attempted': False, 'delivered_at': ''}
            data['items'].append(item)
            pending = self._pending_items(data)
            if len(pending) > PENDING_LIMIT:
                self._merge_overflow(data, pending)
            self._write(data)
            return item

    @staticmethod
    def _merge_overflow(data, pending):
        """Keep the queue bounded by folding older pending facts into the newest line."""
        extra, newest = pending[:-PENDING_LIMIT + 1], pending[-1]
        facts = [part for item in [*extra, newest] for part in str(item.get('text') or '').split('；')]
        newest['text'] = '；'.join(dict.fromkeys(part for part in facts if part))[:MAX_TEXT]
        dropped = {id(item) for item in extra}
        data['items'] = [item for item in data['items'] if id(item) not in dropped]

    def pending(self):
        with self.lock:
            return list(self._pending_items(self._read()))

    def due_wake(self, now=None):
        """Pending facts whose merge window has closed and whose wake was not tried yet."""
        now = now or _now()
        with self.lock:
            due = []
            for item in self._pending_items(self._read()):
                if item.get('wake_attempted'):
                    continue
                try:
                    created = datetime.fromisoformat(item.get('at', ''))
                except (TypeError, ValueError):
                    created = now
                if (now - created).total_seconds() >= WAKE_DELAY_SECONDS:
                    due.append(item)
            return due

    def claim_wake(self, now=None):
        """(reason text, ids) for one notice wake; state changes only after the request is sent."""
        due = self.due_wake(now)
        if not due:
            return '', ()
        return '；'.join(str(item.get('text') or '') for item in due), tuple(item['id'] for item in due)

    def mark_wake_delivered(self, ids):
        self._finish(ids, delivered=True)

    def mark_wake_failed(self, ids):
        """The wake request never went out: keep the facts for the next ordinary chat."""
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
                kept = [item for item in data['items']
                        if item.get('state') == 'pending' or item in data['items'][-20:]]
                data['items'] = kept[-20:]
                self._write(data)

    def chat_context(self):
        """The block injected into one ordinary chat request (marks delivery on send)."""
        with self.lock:
            pending = self._pending_items(self._read())
            if not pending:
                self._offered = ('', ())
                return ''
            lines = [BLOCK_TITLE]
            lines.extend(f'- {item.get("text")}' for item in pending[-PENDING_LIMIT:])
            block = '\n'.join(lines)
            self._offered = (block, tuple(item['id'] for item in pending[-PENDING_LIMIT:]))
            return block

    def confirm_delivery(self, messages):
        """Confirm a chat request actually carried the block."""
        with self.lock:
            block, ids = self._offered
            if not ids or not any(isinstance(message.get('content'), str) and block in message['content']
                                  for message in messages or ()):
                return
            self._offered = ('', ())
            self._finish(ids, delivered=True)
