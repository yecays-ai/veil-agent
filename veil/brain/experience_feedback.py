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


def _read_jsonl_safe(path: Path):
    """Read complete JSON object lines, ignoring any truncated trailing crash fragment."""
    if not path.is_file():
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
                    continue
                if isinstance(item, dict):
                    rows.append(item)
    except OSError:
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
        self._scan_cache = None

    @property
    def role_dir(self) -> Path:
        return Path(self.store.root) / self.role

    @property
    def path(self) -> Path:
        return self.role_dir / FEEDBACK_FILENAME

    @staticmethod
    def _row_keys(row, keys, reserved):
        key = row.get('idem_key')
        if isinstance(key, str) and key:
            keys.add(key)
        else:
            keys.add(make_idem_key(
                row.get('request_id'), row.get('exp_id'),
                row.get('event_type'), row.get('result_id'),
            ))
        if (row.get('event_type') in ('trial_reserved', 'trial_started', 'trial_delivered', 'trial_outcome')
                and row.get('exp_id')):
            reserved.add(str(row.get('exp_id')))
        if row.get('event_type') == 'trial_cancelled' and row.get('trial_id'):
            # Cancellation releases the reservation but keeps all other trial rows intact.
            cancelled = row.get('exp_id')
            if cancelled:
                reserved.discard(str(cancelled))

    def _scan_new_rows_locked(self, path, offset, keys, reserved):
        try:
            with path.open('rb') as handle:
                handle.seek(offset)
                data = handle.read()
        except OSError:
            return offset
        consumed = offset
        for raw in data.splitlines(keepends=True):
            if not raw.endswith(b'\n'):
                break
            consumed += len(raw)
            try:
                row = json.loads(raw.decode('utf-8', 'replace'))
            except ValueError:
                continue
            if isinstance(row, dict):
                self._row_keys(row, keys, reserved)
        return consumed

    @staticmethod
    def _prefix_sha(path, length):
        if length <= 0:
            return ''
        try:
            with path.open('rb') as handle:
                return hashlib.sha256(handle.read(length)).hexdigest()
        except OSError:
            return ''

    def _scan_state_locked(self):
        """Incrementally rebuild idempotency keys from only the appended tail of the ledger."""
        path = self.path
        try:
            size = path.stat().st_size if path.is_file() else 0
        except OSError:
            size = 0
        cache = self._scan_cache
        keys, reserved = set(), set()
        offset = 0
        if (isinstance(cache, dict) and size >= cache.get('offset', 0)
                and cache.get('offset', 0) > 0):
            sig = self._prefix_sha(path, cache.get('head_len', 0))
            if sig == cache.get('head_sha'):
                offset = int(cache['offset'])
                keys = cache.get('keys') if isinstance(cache.get('keys'), set) else set()
                reserved = cache.get('reserved') if isinstance(cache.get('reserved'), set) else set()
        consumed = self._scan_new_rows_locked(path, offset, keys, reserved)
        head_len = min(consumed, 4096)
        self._scan_cache = {
            'offset': consumed,
            'head_len': head_len,
            'head_sha': self._prefix_sha(path, head_len),
            'keys': keys,
            'reserved': reserved,
        }
        return keys, reserved

    def _append_records(self, records, *, reject_trial_exp_ids=(), prelocked=False):
        """Append under the role write lock (or under a caller-held write lock)."""
        if not records:
            return []
        if prelocked:
            return self._append_records_locked(records, reject_trial_exp_ids=reject_trial_exp_ids)
        with write_lock(self.store, self.role):
            return self._append_records_locked(records, reject_trial_exp_ids=reject_trial_exp_ids)

    def _append_records_locked(self, records, *, reject_trial_exp_ids=()):
        """Atomically append deduplicated records; the caller holds the role write lock."""
        if not records:
            return []
        self.role_dir.mkdir(parents=True, exist_ok=True)
        written = []
        with self._mutex:
            seen, reserved = self._scan_state_locked()
            if reserved & {str(e) for e in reject_trial_exp_ids if e}:
                return []
            to_write = []
            pending_keys, pending_reserved, pending_release = set(), set(), set()
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                req_id = str(rec.get('request_id') or '').strip()
                exp_id = str(rec.get('exp_id') or '').strip()
                ev_type = str(rec.get('event_type') or '').strip()
                res_id = str(rec.get('result_id') or '').strip()
                if not ev_type or not res_id:
                    continue
                idem_key = make_idem_key(req_id, exp_id, ev_type, res_id)
                if idem_key in seen or idem_key in pending_keys:
                    continue
                pending_keys.add(idem_key)
                if ev_type in ('trial_reserved', 'trial_started', 'trial_delivered', 'trial_outcome') and exp_id:
                    pending_reserved.add(exp_id)
                elif ev_type == 'trial_cancelled' and exp_id:
                    pending_release.add(exp_id)
                event_id = str(rec.get('event_id') or '').strip()
                if not event_id:
                    event_id = 'fb-' + hashlib.sha256(idem_key.encode('utf-8')).hexdigest()[:16]
                payload = {
                    'schema_version': FEEDBACK_SCHEMA_VERSION,
                    'event_id': event_id,
                    'idem_key': idem_key,
                    'at': str(rec.get('at') or self._now()),
                    'role': self.role,
                    'request_id': req_id,
                    'exp_id': exp_id,
                    'event_type': ev_type,
                    'result_id': res_id,
                }
                for key, value in rec.items():
                    if key in payload:
                        continue
                    payload[key] = value
                to_write.append(payload)
            if not to_write:
                return []
            # Rewrite/append cleanly: ensure existing file ends with newline before appending
            # and fsync so power/process loss never loses committed records.
            need_prefix_nl = False
            if self.path.is_file() and self.path.stat().st_size > 0:
                try:
                    with self.path.open('rb') as check:
                        check.seek(-1, os.SEEK_END)
                        need_prefix_nl = check.read(1) != b'\n'
                except OSError:
                    need_prefix_nl = False
            chunk = ('\n' if need_prefix_nl else '') + ''.join(
                json.dumps(item, ensure_ascii=False, separators=(',', ':')) + '\n'
                for item in to_write
            )
            with self.path.open('a', encoding='utf-8') as handle:
                handle.write(chunk)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            seen.update(pending_keys)
            reserved.update(pending_reserved)
            reserved.difference_update(pending_release)
            try:
                new_offset = self.path.stat().st_size
            except OSError:
                new_offset = self._scan_cache.get('offset', 0) if isinstance(self._scan_cache, dict) else 0
            head_len = min(new_offset, 4096)
            self._scan_cache = {
                'offset': new_offset,
                'head_len': head_len,
                'head_sha': self._prefix_sha(self.path, head_len),
                'keys': seen,
                'reserved': reserved,
            }
            written = to_write
        return written

    def read_all(self):
        with self._mutex:
            return _read_jsonl_safe(self.path)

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
        rows = self.read_all()
        by_id = {str(row.get('event_id') or ''): row for row in rows if isinstance(row, dict)}
        state = self._removal_state(rows)
        stamp = self._now()
        records = []
        for event_id in dict.fromkeys(wanted):
            row = by_id.get(event_id)
            if row is None:
                continue
            current = state.get(event_id, 'active')
            if action == 'remove' and current == 'removed':
                continue
            if action == 'restore' and current != 'removed':
                continue
            records.append({
                'request_id': '',
                'exp_id': str(row.get('exp_id') or ''),
                'event_type': 'feedback_removed' if action == 'remove' else 'feedback_restored',
                'result_id': f'{action}:{event_id}:{uuid.uuid4().hex[:10]}',
                'removed_event_id': event_id,
                'removed_event_type': str(row.get('event_type') or ''),
                'actor': 'lan',
                'note': _sanitize_text(note, 200),
                'at': stamp,
            })
        return self._append_records(records)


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
            self._scan_cache = None
        return markers
