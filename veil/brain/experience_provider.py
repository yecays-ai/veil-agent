"""Evidence freshness and compatibility helpers for preserved legacy experience records."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path



# One synchronous chat turn shares this wall-clock budget for *all* evidence reads.
EVIDENCE_BUDGET_MS = 150
# A long task record is a single JSON document; never read an unbounded file inside a chat turn.
MAX_EVIDENCE_BYTES = 512 * 1024
MAX_CACHE_ENTRIES = 512
MAX_TOPIC_CHARS = 400
EVIDENCE_KINDS = frozenset({'memory', 'event', 'chat', 'autonomy', 'tool', 'long_task', 'ongoing'})
_CORE_KINDS = {
    'L1_user_feedback': frozenset({'chat', 'memory', 'event'}),
    'L2_objective_action': frozenset({'tool', 'long_task', 'autonomy', 'ongoing'}),
    'L3_autonomy_reflection': frozenset({'autonomy'}),
}
_DATA_START = '<<<EXPERIENCE_DATA'
_DATA_END = '<<<END_EXPERIENCE_DATA'


def clean_experience_text(value, *, limit=MAX_TOPIC_CHARS):
    """Render untrusted experience prose as one bounded data field.

    Control characters and the data-boundary markers are removed so a stored
    experience can never close its own data block and appear to be instructions.
    """
    text = ''.join(char for char in str(value or '') if char in '\n\t' or ord(char) >= 32)
    text = ' '.join(text.split())
    for marker in (_DATA_START, _DATA_END):
        text = text.replace(marker, '')
    return text[:limit]


def evidence_refs_of(candidate):
    refs = candidate.get('evidence_refs') if isinstance(candidate, dict) else None
    return [ref for ref in (refs or ()) if isinstance(ref, str) and ':' in ref and ref.split(':', 1)[1]]


def core_evidence_refs(candidate):
    """The evidence that must still be provable before a partially stale hint is allowed.

    L1/L2/L3 candidates stay usable only while at least one objective origin-tier
    reference is valid; L4/legacy candidates must keep *every* reference because
    nothing else anchors them.
    """
    refs = evidence_refs_of(candidate)
    stored = candidate.get('core_evidence_refs')
    if isinstance(stored, list) and stored:
        core = [ref for ref in stored if isinstance(ref, str) and ref in refs]
        if core:
            return core
    tier = str(candidate.get('origin_evidence_tier') or '')
    kinds = _CORE_KINDS.get(tier)
    if kinds is None:
        return list(refs)
    core = [ref for ref in refs if ref.split(':', 1)[0] in kinds]
    return core or list(refs)


def _sha(value):
    return hashlib.sha256(str(value).encode('utf-8', 'replace')).hexdigest()


def experience_embedding_text(row):
    return f"{row.get('trigger_condition', '')}\n{row.get('guidance', '')}"


def _digest(value):
    return _sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')))


_TRACKED_EVOLUTION_REASONS = ('事件故事', '经历整理', 'hold(target_id)')
_AUTOMATED_STORY_SOURCES = frozenset({'stage', 'tidy', 'model+merge'})
_LARGE_JSONL_BYTES = 2 * 1024 * 1024
_SOURCE_CACHE_LIMIT = 8
_LARGE_HITS_LIMIT = 256


class _Deadline:
    def __init__(self, milliseconds=EVIDENCE_BUDGET_MS):
        self.end = time.monotonic() + max(1, int(milliseconds)) / 1000.0

    def expired(self):
        return time.monotonic() >= self.end

    def remaining(self):
        return max(0.0, self.end - time.monotonic())


class EvidenceValidator:
    """Validate role-local evidence under one wall-clock budget and fail closed."""

    def __init__(self, cfg, store, *, memory=None, profile=None):
        self.role = str(cfg.id)
        self.store = store
        self.memory = memory
        self.profile = profile
        self._lock = threading.RLock()
        self._cache = {}
        self._cache_db_key = None
        self._source_cache = {}
        self._large_hits = {}

    @property
    def role_dir(self):
        return Path(self.store.root) / self.role

    @staticmethod
    def _file_fingerprint(path):
        try:
            with Path(path).open('rb') as handle:
                stat = os.fstat(handle.fileno())
                handle.seek(max(0, stat.st_size - 4096))
                tail = hashlib.sha256(handle.read()).hexdigest()
            return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, tail)
        except OSError:
            return None

    def _db_path(self):
        authority = getattr(self.memory, 'brain_authority', None)
        path = getattr(authority, 'db_path', None)
        return Path(path) if path else self.role_dir / 'brain.db'

    def _db_fingerprint(self, deadline):
        """A fingerprint that also covers pending deletions (cache must not outlive them)."""
        path = self._db_path()
        if not path.is_file() or deadline.expired():
            return None
        try:
            timeout = max(0.01, min(0.15, deadline.remaining()))
            conn = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=timeout)
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                row = conn.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
                pending = ()
                if 'delete_requests' in tables:
                    pending = tuple(sorted(str(item[0]) for item in conn.execute(
                        "SELECT memory_id FROM delete_requests WHERE status='pending'")))
            finally:
                conn.close()
            return ('digest', row[0] if row and row[0] else '', 'pending', _digest(list(pending)))
        except sqlite3.Error:
            return None

    def _prune_cache(self, db_key):
        with self._lock:
            if db_key != self._cache_db_key:
                self._cache = {}
                self._cache_db_key = db_key
            elif len(self._cache) > MAX_CACHE_ENTRIES:
                for key in list(self._cache)[:len(self._cache) - MAX_CACHE_ENTRIES]:
                    self._cache.pop(key, None)

    def _cache_get(self, key):
        with self._lock:
            return self._cache.get(key)

    def _cache_put(self, key, value):
        with self._lock:
            if len(self._cache) >= MAX_CACHE_ENTRIES:
                for old in list(self._cache)[:max(1, MAX_CACHE_ENTRIES // 4)]:
                    self._cache.pop(old, None)
            self._cache[key] = value

    def _jsonl_rows(self, name, deadline):
        path = self.role_dir / name
        fingerprint = self._file_fingerprint(path)
        if fingerprint is None:
            return None, None
        dev, ino, size, _mtime_ns, _tail = fingerprint
        with self._lock:
            cached = self._source_cache.get(name)
            if cached and cached['fingerprint'] == fingerprint:
                return cached['rows'], fingerprint
            if (cached and cached['dev'] == dev and cached['ino'] == ino
                    and size > cached['offset']):
                rows = list(cached['rows'])
                offset = cached['offset']
            else:
                rows = []
                offset = 0
        try:
            with path.open('rb') as handle:
                if offset:
                    handle.seek(offset)
                for idx, raw_line in enumerate(handle):
                    if (idx & 1023) == 0 and deadline.expired():
                        return None, fingerprint
                    if not raw_line.strip():
                        continue
                    item = json.loads(raw_line.decode('utf-8'))
                    if isinstance(item, dict):
                        rows.append(item)
                end_offset = handle.tell()
        except (OSError, ValueError, UnicodeError):
            return None, fingerprint
        if deadline.expired():
            return None, fingerprint
        with self._lock:
            if len(self._source_cache) >= _SOURCE_CACHE_LIMIT and name not in self._source_cache:
                oldest = next(iter(self._source_cache))
                self._source_cache.pop(oldest, None)
            self._source_cache[name] = {
                'dev': dev, 'ino': ino, 'offset': end_offset,
                'fingerprint': fingerprint, 'rows': rows,
            }
        return rows, fingerprint

    def _find_jsonl_matches(self, name, ref_id, keys, deadline):
        """Find matching JSONL rows without re-parsing multi-megabyte append logs under 150ms."""
        path = self.role_dir / name
        fingerprint = self._file_fingerprint(path)
        if fingerprint is None:
            return None
        dev, ino, size, _mtime_ns, _tail = fingerprint
        if size <= _LARGE_JSONL_BYTES:
            rows, _ = self._jsonl_rows(name, deadline)
            if rows is None:
                return None
            return [row for row in rows if self._row_matches(row, ref_id, keys)]

        with self._lock:
            cached = self._source_cache.get(name)
            if cached and cached['fingerprint'] == fingerprint:
                return [row for row in cached['rows'] if self._row_matches(row, ref_id, keys)]
            large = self._large_hits.get(name)
            hit_key = (ref_id, tuple(keys))
            if large and large['dev'] == dev and large['ino'] == ino and size >= large['last_size']:
                hit = large['hits'].get(hit_key)
                if hit is not None:
                    hit_offset, hit_fp, hit_matches = hit
                    if hit_fp == fingerprint:
                        return list(hit_matches)
                    if size > hit_offset:
                        matches = list(hit_matches)
                        offset = hit_offset
                    else:
                        matches = []
                        offset = 0
                else:
                    matches = []
                    offset = 0
            else:
                matches = []
                offset = 0

        needle = ref_id.encode('utf-8')
        non_ascii = not ref_id.isascii()
        try:
            with path.open('rb') as handle:
                if offset:
                    handle.seek(offset)
                for idx, raw_line in enumerate(handle):
                    if (idx & 2047) == 0 and deadline.expired():
                        return None
                    if needle not in raw_line and not (non_ascii and b'\\u' in raw_line):
                        continue
                    if not raw_line.strip():
                        continue
                    item = json.loads(raw_line.decode('utf-8'))
                    if isinstance(item, dict) and self._row_matches(item, ref_id, keys):
                        matches.append(item)
                end_offset = handle.tell()
        except (OSError, ValueError, UnicodeError):
            return None
        if deadline.expired():
            return None
        with self._lock:
            large = self._large_hits.get(name)
            if not (large and large['dev'] == dev and large['ino'] == ino and size >= large['last_size']):
                large = {'dev': dev, 'ino': ino, 'last_size': size, 'hits': {}}
                self._large_hits[name] = large
            else:
                large['last_size'] = size
            if len(large['hits']) >= _LARGE_HITS_LIMIT and hit_key not in large['hits']:
                large['hits'].pop(next(iter(large['hits'])), None)
            large['hits'][hit_key] = (end_offset, fingerprint, list(matches))
        return matches

    @staticmethod
    def _row_matches(row, ref_id, keys):
        if row.get('deleted') or row.get('withdrawn') or row.get('retracted'):
            return False
        return any(str(row.get(key) or '') == ref_id for key in keys)

    def _pending_memory_ids(self, conn, tables):
        if 'delete_requests' not in tables:
            return set()
        return {str(item[0]) for item in conn.execute(
            "SELECT memory_id FROM delete_requests WHERE status='pending'") if item[0]}

    def _memory_state(self, conn, memory_id, tables, pending):
        row = conn.execute(
            "SELECT body, title, type, bucket, is_tombstone, is_deleted FROM memories WHERE id=?",
            (memory_id,),
        ).fetchone()
        if row is None:
            return 'invalid', ''
        body, title, kind, bucket, tombstone, deleted = row
        if tombstone or deleted or str(memory_id) in pending:
            return 'invalid', ''
        if str(bucket or '') == 'archive' or str(kind or '') == 'archived':
            return 'invalid', ''
        return 'valid', _digest({
            'body': body, 'title': title, 'type': kind, 'bucket': bucket,
        })

    def _event_state(self, conn, event_id, tables, pending, deadline):
        cursor = conn.execute('SELECT * FROM events WHERE event_id=?', (event_id,))
        row = cursor.fetchone()
        if row is None:
            return 'invalid', ''
        columns = [item[0] for item in cursor.description]
        data = dict(zip(columns, row))
        linked = str(data.get('memory_id') or '')
        sources = [str(item[0]) for item in conn.execute(
            'SELECT memory_id FROM event_sources WHERE event_id=? ORDER BY ord', (event_id,)) if item[0]]
        source_memory_ids = [value for value in [linked, *sources] if value]
        live = []
        digest_parts = {'event': data}
        for memory_id in source_memory_ids[:8]:
            state, fingerprint = self._memory_state(conn, memory_id, tables, pending)
            if state == 'valid':
                live.append(memory_id)
                digest_parts.setdefault('memories', {})[memory_id] = fingerprint
            if deadline.expired():
                return 'unavailable', ''
        if not source_memory_ids:
            return 'invalid', ''
        if not live:
            return 'invalid', ''
        return 'valid', _digest(digest_parts)

    def _validate_chat(self, ref_id, deadline):
        lookup = getattr(self.profile, '_chat_lookup', None)
        if callable(lookup):
            try:
                row, status = lookup(ref_id, deadline)
            except Exception:
                return 'unavailable', ''
            if status == 'missing':
                return 'invalid', ''
            if status != 'ok' or not isinstance(row, dict):
                return 'unavailable', ''
            return 'valid', _digest({
                'speaker': row.get('role'), 'content': row.get('content') or row.get('text'),
                'time': row.get('time'), 'message_id': row.get('message_id') or row.get('id'),
            })
        matches = self._find_jsonl_matches('chat.jsonl', ref_id, ('message_id', 'id'), deadline)
        if matches is None:
            return 'unavailable', ''
        if len(matches) != 1:
            return 'invalid', ''
        row = matches[0]
        return 'valid', _digest({
            'speaker': row.get('role'), 'content': row.get('content') or row.get('text'),
            'time': row.get('time'), 'message_id': row.get('message_id') or row.get('id'),
        })

    @staticmethod
    def _valid_autonomy_row(row):
        if not isinstance(row, dict):
            return False
        if row.get('deleted') or row.get('withdrawn') or row.get('retracted'):
            return False
        audit = row.get('output_audit')
        if isinstance(audit, dict):
            issues = audit.get('issues')
            if audit.get('clean') is False or (isinstance(issues, list) and bool(issues)):
                return False
            if audit.get('clean') is True:
                return True
        return bool(
            row.get('result') or row.get('decision') or row.get('summary')
            or row.get('output') or row.get('tools') or row.get('status')
            or row.get('finished_at') or row.get('ended_at')
        )

    def _validate_autonomy(self, ref_id, deadline):
        matches = self._find_jsonl_matches('autonomy.jsonl', ref_id, ('started_at',), deadline)
        if matches is None:
            return 'unavailable', ''
        for row in matches:
            if not self._valid_autonomy_row(row):
                return 'invalid', ''
            return 'valid', _digest({key: row.get(key) for key in (
                'started_at', 'ended_at', 'summary', 'output', 'output_audit', 'result', 'status', 'tools')})
        return 'invalid', ''

    def _validate_tool(self, ref_id, deadline):
        matches = self._find_jsonl_matches(
            'tools.jsonl', ref_id, ('call_id', 'request_id', 'result_id', 'id'), deadline)
        if matches is None:
            return 'unavailable', ''
        for row in matches:
            return 'valid', _digest({key: row.get(key) for key in (
                'call_id', 'request_id', 'result_id', 'id', 'tool', 'state', 'summary', 'result',
                'started_at', 'finished_at')})
        return 'invalid', ''

    def _validate_long_task(self, ref_id, deadline):
        path = self.role_dir / 'long-task.json'
        if deadline.expired():
            return 'unavailable', ''
        try:
            size = path.stat().st_size
            if size > MAX_EVIDENCE_BYTES:
                return 'unavailable', ''
            with path.open('r', encoding='utf-8') as handle:
                raw = handle.read(MAX_EVIDENCE_BYTES + 1)
            if len(raw.encode('utf-8', 'replace')) > MAX_EVIDENCE_BYTES:
                return 'unavailable', ''
            if deadline.expired():
                return 'unavailable', ''
            row = json.loads(raw)
        except FileNotFoundError:
            return 'invalid', ''
        except (OSError, ValueError, UnicodeError):
            return 'unavailable', ''
        if deadline.expired():
            return 'unavailable', ''
        if not isinstance(row, dict) or str(row.get('task_id') or '') != ref_id:
            return 'invalid', ''
        if row.get('deleted') or row.get('withdrawn') or row.get('retracted'):
            return 'invalid', ''
        return 'valid', _digest(row)

    def _validate_ongoing(self, ref_id, deadline):
        if deadline.expired():
            return 'unavailable', ''
        path = self.role_dir / 'learned-context.json'
        try:
            if not path.is_file():
                return 'invalid', ''
            if path.stat().st_size > MAX_EVIDENCE_BYTES:
                return 'unavailable', ''
            with path.open('r', encoding='utf-8') as handle:
                text = handle.read(MAX_EVIDENCE_BYTES + 1)
            if len(text.encode('utf-8', 'replace')) > MAX_EVIDENCE_BYTES or deadline.expired():
                return 'unavailable', ''
            raw = json.loads(text)
        except (OSError, ValueError, UnicodeError):
            return 'unavailable', ''
        if not isinstance(raw, dict):
            return 'unavailable', ''
        ongoing = raw.get('ongoing')
        items = ongoing.get('items') if isinstance(ongoing, dict) else ongoing
        if not isinstance(items, list):
            return 'invalid', ''
        for item in items:
            if not isinstance(item, dict) or str(item.get('id') or '') != ref_id:
                continue
            if item.get('deleted') or item.get('withdrawn') or item.get('retracted'):
                return 'invalid', ''
            return 'valid', _digest({
                'id': item.get('id'), 'text': item.get('text'), 'status': item.get('status'),
                'due': item.get('due'), 'due_at': item.get('due_at'), 'overdue': item.get('overdue'),
            })
        return 'invalid', ''

    def _resolve(self, kind, ref_id, deadline):
        if kind == 'chat':
            return self._validate_chat(ref_id, deadline)
        if kind in ('autonomy', 'tool', 'long_task', 'ongoing'):
            if kind == 'autonomy':
                return self._validate_autonomy(ref_id, deadline)
            if kind == 'tool':
                return self._validate_tool(ref_id, deadline)
            if kind == 'ongoing':
                return self._validate_ongoing(ref_id, deadline)
            return self._validate_long_task(ref_id, deadline)
        if kind not in ('memory', 'event'):
            return 'unavailable', ''
        db_key = self._db_fingerprint(deadline)
        if db_key is None:
            return 'unavailable', ''
        self._prune_cache(db_key)
        cache_key = (kind, ref_id, db_key)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        path = self._db_path()
        try:
            timeout = max(0.01, min(0.15, deadline.remaining()))
            conn = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=timeout)
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                pending = self._pending_memory_ids(conn, tables)
                if kind == 'memory':
                    result = self._memory_state(conn, ref_id, tables, pending)
                else:
                    result = self._event_state(conn, ref_id, tables, pending, deadline)
            finally:
                conn.close()
        except sqlite3.Error:
            result = ('unavailable', '')
        self._cache_put(cache_key, result)
        return result

    def current_fingerprints(self, refs, *, milliseconds=EVIDENCE_BUDGET_MS, deadline=None):
        """Current content fingerprints for evidence that is definitively valid now."""
        deadline = deadline or _Deadline(milliseconds)
        out = {}
        for ref in refs:
            if deadline.expired():
                break
            kind, ref_id = ref.split(':', 1)
            state, fingerprint = self._resolve(kind, ref_id, deadline)
            if state == 'valid' and fingerprint:
                out[ref] = fingerprint
        return out

    def _allows_tracked_evolution(self, kind, ref_id, deadline):
        """Keep candidates valid across tracked event/experience growth unless user-edited or invalid."""
        path = self._db_path()
        if not path.is_file() or deadline.expired():
            return False
        db_key = self._db_fingerprint(deadline)
        if db_key is None:
            return False
        self._prune_cache(db_key)
        cache_key = ('tracked_evo', kind, ref_id, db_key)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        allowed = False
        try:
            timeout = max(0.01, min(0.15, deadline.remaining()))
            conn = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=timeout)
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                pending = self._pending_memory_ids(conn, tables)
                memory_id = ref_id
                if kind == 'event':
                    ev = conn.execute(
                        'SELECT memory_id, status, story_source FROM events WHERE event_id=?',
                        (ref_id,),
                    ).fetchone()
                    if ev is None:
                        self._cache_put(cache_key, False)
                        return False
                    ev_mem, ev_status, story_source = ev
                    if str(ev_status or '') in ('merged', 'closed'):
                        self._cache_put(cache_key, False)
                        return False
                    if str(story_source or '') not in _AUTOMATED_STORY_SOURCES:
                        self._cache_put(cache_key, False)
                        return False
                    if 'event_ledger' in tables:
                        has_ev_op = conn.execute(
                            "SELECT 1 FROM event_ledger WHERE event_id=? "
                            "AND kind IN ('event-revision', 'event-op', 'stage-commit') LIMIT 1",
                            (ref_id,),
                        ).fetchone()
                        if has_ev_op is None:
                            self._cache_put(cache_key, False)
                            return False
                    memory_id = str(ev_mem or '')
                if memory_id:
                    if 'sidecar_state' in tables:
                        sc = conn.execute(
                            'SELECT locked, lan_edited, merged_into FROM sidecar_state WHERE memory_id=?',
                            (memory_id,),
                        ).fetchone()
                        if sc and (sc[0] or sc[1] or sc[2]):
                            self._cache_put(cache_key, False)
                            return False
                    mem_state, _ = self._memory_state(conn, memory_id, tables, pending)
                    if mem_state != 'valid':
                        self._cache_put(cache_key, False)
                        return False
                    body = conn.execute('SELECT body FROM memories WHERE id=?', (memory_id,)).fetchone()[0]
                    write = conn.execute(
                        "SELECT detail_json FROM write_journal WHERE memory_id=? "
                        "AND operation IN ('create', 'update') ORDER BY seq DESC LIMIT 1",
                        (memory_id,),
                    ).fetchone()
                    if not write or json.loads(write[0]).get('body_sha256') != _sha(body):
                        self._cache_put(cache_key, False)
                        return False
                    if 'versions' in tables:
                        ver = conn.execute(
                            'SELECT operation_reason FROM versions WHERE memory_id=? ORDER BY seq DESC LIMIT 1',
                            (memory_id,),
                        ).fetchone()
                        if ver is not None:
                            allowed = str(ver[0] or '').startswith(_TRACKED_EVOLUTION_REASONS)
                        elif kind == 'event':
                            allowed = True
                    elif kind == 'event':
                        allowed = True
            finally:
                conn.close()
        except (sqlite3.Error, ValueError, TypeError):
            allowed = False
        self._cache_put(cache_key, allowed)
        return allowed

    def validate_detailed(self, candidate, *, milliseconds=EVIDENCE_BUDGET_MS, deadline=None):
        """Return (state, detail) with both raw and fingerprint-checked evidence states."""
        refs = evidence_refs_of(candidate)
        if not refs:
            return 'invalid', {'raw': {}, 'effective': {}}
        deadline = deadline or _Deadline(milliseconds)
        recorded = candidate.get('evidence_fingerprints')
        recorded = recorded if isinstance(recorded, dict) else {}
        raw, effective = {}, {}
        for ref in refs:
            if deadline.expired():
                raw[ref] = effective[ref] = 'unavailable'
                continue
            kind, ref_id = ref.split(':', 1)
            state, fingerprint = self._resolve(kind, ref_id, deadline)
            raw[ref] = state
            if state == 'valid':
                expected = recorded.get(ref)
                if not isinstance(expected, str) or not expected:
                    # No formation-time baseline: this is an old/unverified row and its
                    # current body cannot be proven to be the body the experience used.
                    state = 'unavailable'
                elif expected != fingerprint:
                    if kind in ('memory', 'event') and self._allows_tracked_evolution(kind, ref_id, deadline):
                        state = 'valid'
                    else:
                        state = 'invalid'
            effective[ref] = state
        values = list(effective.values())
        if all(state == 'valid' for state in values):
            return 'valid', {'raw': raw, 'effective': effective}
        core = [effective[ref] for ref in core_evidence_refs(candidate) if ref in effective]
        if 'valid' in core:
            return 'partial_stale', {'raw': raw, 'effective': effective}
        if 'invalid' in values:
            return 'invalid', {'raw': raw, 'effective': effective}
        return 'unavailable', {'raw': raw, 'effective': effective}

    def validate(self, candidate, *, milliseconds=EVIDENCE_BUDGET_MS, deadline=None):
        """Return valid | partial_stale | invalid | unavailable under the P7-0 rules.

        ``invalid`` means the referenced record (or its content) definitively changed
        or disappeared. ``unavailable`` means freshness could not be proven within the
        shared budget; callers pause injection but must not demote the candidate.
        """
        return self.validate_detailed(candidate, milliseconds=milliseconds, deadline=deadline)[0]
