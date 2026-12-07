"""Read and manage the role-local history of P7 experience feedback."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
import weakref
from datetime import datetime
from pathlib import Path

from veil.brain.content_safety import contains_secret as _contains_secret
from veil.brain.storage.brain_lock import write_lock


FEEDBACK_FILENAME = 'experience-feedback.jsonl'
FEEDBACK_SCHEMA_VERSION = 'p7.feedback.v1'
VALID_EVIDENCE_REF_RE = re.compile(r'^(memory|event|chat|autonomy|tool|long_task|ongoing):[A-Za-z0-9._:@+-]{1,120}$')

def _now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _sanitize_text(value, limit=300):
    text = ''.join(ch for ch in str(value or '') if ch in '\n\t' or ord(ch) >= 32).strip()
    if not text:
        return ''
    if _contains_secret(text):
        return '[redacted]'
    return text[:limit]


def make_idem_key(request_id, exp_id, event_type, result_id):
    return f'{str(request_id or "").strip()}|{str(exp_id or "").strip()}|{str(event_type or "").strip()}|{str(result_id or "").strip()}'


def _read_jsonl_safe(path: Path, *, strict=False):
    """Read complete JSON object lines, ignoring any truncated trailing crash fragment."""
    if not strict and not path.is_file():
        return []
    rows = []
    try:
        with path.open('r', encoding='utf-8', errors='replace') as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    if strict:
                        raise
                    continue
                if isinstance(item, dict):
                    rows.append(item)
    except OSError:
        if strict:
            raise
        return []
    return rows


class ExperienceFeedbackLedger:
    """Atomic, idempotent, crash-recoverable feedback ledger per role."""

    _ROLE_LOCKS = weakref.WeakValueDictionary()
    _ROLE_LOCKS_MUTEX = threading.Lock()

    def __init__(self, store, role, *, now_fn=None):
        self.store = store
        self.role = str(role)
        self._now = now_fn or _now
        lock_key = (os.path.normcase(os.path.abspath(str(store.root))), self.role)
        with self._ROLE_LOCKS_MUTEX:
            self._mutex = self._ROLE_LOCKS.setdefault(lock_key, threading.RLock())

    @property
    def role_dir(self) -> Path:
        return Path(self.store.root) / self.role

    @property
    def path(self) -> Path:
        return self.role_dir / FEEDBACK_FILENAME

    def read_all(self, *, strict=False):
        with self._mutex:
            return _read_jsonl_safe(self.path, strict=strict)

    @staticmethod
    def _removal_state(rows):
        """Map removed event_id -> latest action ('removed' or 'restored')."""
        state = {}
        for row in rows or ():
            kind = str(row.get('event_type') or '')
            target = str(row.get('removed_event_id') or '')
            if not target:
                continue
            if kind in ('feedback_removed', 'feedback_purged'):
                state[target] = 'removed'
            elif kind == 'feedback_restored':
                state[target] = 'restored'
        return state

    def read_active_rows(self):
        """Feedback rows that still participate in statistics; removals are append-only tombstones."""
        rows = self.read_all()
        state = self._removal_state(rows)
        return [row for row in rows
                if row.get('event_type') not in ('feedback_removed', 'feedback_purged', 'feedback_restored')
                and state.get(str(row.get('event_id') or ''), 'active') != 'removed']

    def remove_events(self, event_ids, *, action='remove', note=''):
        """Append a tombstone (remove) or a restore record for existing feedback events."""
        if action not in ('remove', 'restore'):
            return []
        wanted = [str(item) for item in (event_ids or ()) if item]
        if not wanted:
            return []
        with write_lock(self.store, self.role), self._mutex:
            rows = _read_jsonl_safe(self.path)
            by_id = {str(row.get('event_id') or ''): row for row in rows}
            state = self._removal_state(rows)
            stamp = self._now()
            records = []
            for event_id in dict.fromkeys(wanted):
                row = by_id.get(event_id)
                removed = state.get(event_id) == 'removed'
                if row is None or removed == (action == 'remove'):
                    continue
                exp_id = str(row.get('exp_id') or '')
                event_type = 'feedback_removed' if action == 'remove' else 'feedback_restored'
                result_id = f'{action}:{event_id}:{uuid.uuid4().hex[:10]}'
                idem_key = make_idem_key('', exp_id, event_type, result_id)
                records.append({
                    'schema_version': FEEDBACK_SCHEMA_VERSION, 'role': self.role,
                    'request_id': '', 'exp_id': exp_id, 'event_type': event_type,
                    'result_id': result_id, 'idem_key': idem_key, 'at': stamp,
                    'event_id': 'fb-' + hashlib.sha256(idem_key.encode('utf-8')).hexdigest()[:16],
                    'removed_event_id': event_id,
                    'removed_event_type': str(row.get('event_type') or ''),
                    'actor': 'lan', 'note': _sanitize_text(note, 200),
                })
            if not records:
                return []
            data = ''.join(json.dumps(item, ensure_ascii=False, separators=(',', ':')) + '\n'
                           for item in records).encode('utf-8')
            with self.path.open('a+b') as handle:
                if handle.seek(0, os.SEEK_END):
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b'\n':
                        handle.write(b'\n')
                handle.write(data)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            return records

    def purge_events(self, event_ids, *, note=''):
        """Permanently remove feedback rows and rewrite the ledger atomically.

        A `feedback_purged` marker (no original content) remains so backup restore and later
        syncs cannot resurrect the deleted rows.
        """
        wanted = {str(item) for item in (event_ids or ()) if item}
        if not wanted:
            return []
        self.role_dir.mkdir(parents=True, exist_ok=True)
        markers = []
        with write_lock(self.store, self.role), self._mutex:
            rows = _read_jsonl_safe(self.path)
            targets = [row for row in rows if str(row.get('event_id') or '') in wanted]
            if not targets:
                return []
            target_ids = {str(row.get('event_id') or '') for row in targets}
            keep = [row for row in rows
                    if str(row.get('event_id') or '') not in target_ids
                    and str(row.get('removed_event_id') or '') not in target_ids]
            stamp = self._now()
            for row in targets:
                event_id = str(row.get('event_id') or '')
                markers.append({
                    'schema_version': FEEDBACK_SCHEMA_VERSION,
                    'event_id': 'fb-purge-' + hashlib.sha256(event_id.encode('utf-8')).hexdigest()[:16],
                    'idem_key': make_idem_key('', str(row.get('exp_id') or ''), 'feedback_purged', event_id),
                    'at': stamp, 'role': self.role, 'request_id': '',
                    'exp_id': str(row.get('exp_id') or ''),
                    'event_type': 'feedback_purged',
                    'result_id': f'purge:{event_id}',
                    'removed_event_id': event_id,
                    'removed_event_type': str(row.get('event_type') or ''),
                    'actor': 'lan',
                    'note': _sanitize_text(note, 200),
                })
            text = ''.join(json.dumps(item, ensure_ascii=False, separators=(',', ':')) + '\n'
                           for item in [*keep, *markers])
            temporary = self.path.with_name(f'.{self.path.name}.purge-{uuid.uuid4().hex}')
            with temporary.open('w', encoding='utf-8') as handle:
                handle.write(text)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temporary, self.path)
        return markers
