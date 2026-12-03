"""P7 role-local experience hints, configuration and evidence freshness."""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from veil.brain.experience_feedback import ExperienceFeedbackLedger
from veil.brain.learned_context import _lexical_tokens
from veil.brain.storage.brain_lock import write_lock


# Phase 4 M2: P7 independent hint injection and feedback processing are paused
# (even if existing config/settings had enabled=True); code removal is deferred to M5.
P7_PAUSED = True

DEFAULTS = {
    'enabled': False,
    'allow_in_autonomy': True,
    'allow_tool_step_recheck': True,
    'max_items': 4,
    'max_tokens': 600,
}

_BOOL_KEYS = frozenset({
    'enabled', 'allow_in_autonomy', 'allow_tool_step_recheck',
})
_INT_RANGES = {'max_items': (1, 4), 'max_tokens': (120, 600)}
_FLOAT_RANGES = {}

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
EXPERIENCE_DATA_START = '<<<EXPERIENCE_DATA>>>'
EXPERIENCE_DATA_END = '<<<END_EXPERIENCE_DATA>>>'


def _validate_setting(key, value):
    if key in _BOOL_KEYS:
        return value if type(value) is bool else None
    if key in _INT_RANGES:
        if type(value) is not int:
            return None
        low, high = _INT_RANGES[key]
        return value if low <= value <= high else None
    if key in _FLOAT_RANGES:
        try:
            number = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return None
        low, high = _FLOAT_RANGES[key]
        return float(number) if number.is_finite() and Decimal(str(low)) <= number <= Decimal(str(high)) else None
    return None


def settings_from(raw, *, effective=True):
    values = dict(DEFAULTS)
    for key, value in (raw or {}).items():
        if key in DEFAULTS and (checked := _validate_setting(key, value)) is not None:
            values[key] = checked
    if effective and P7_PAUSED:
        values['enabled'] = False
    return values


def load_persisted(store, role):
    try:
        raw = json.loads((Path(store.root) / role / 'experience-injection.json').read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return {}
    return raw if isinstance(raw, dict) else {}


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


@dataclass(frozen=True, slots=True)
class SituationEnvelope:
    """Objective context already available for this turn."""

    text: str
    entry_mode: str = 'chat'
    query_vector: tuple[float, ...] = ()
    wake_context: dict = field(default_factory=dict)
    tool_context: dict = field(default_factory=dict)
    head_covered: frozenset[str] = frozenset()
    recalled_texts: tuple[str, ...] = ()
    session_key: str = ''
    turn_index: int = 0

    @classmethod
    def from_value(cls, value):
        if isinstance(value, cls):
            return value
        return cls(text=value if isinstance(value, str) else '')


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

    def validate_many(self, candidates, *, milliseconds=EVIDENCE_BUDGET_MS, deadline=None):
        deadline = deadline or _Deadline(milliseconds)
        return [self.validate(candidate, deadline=deadline) for candidate in candidates]

    def inspect_ref_tier(self, ref, *, deadline=None, claim_text=''):
        """Programmatically verify one evidence_ref and determine its objective L1-L4 capability.

        Never trusts model self-classification: checks actual speaker role, DB quotes/sources,
        clean autonomy audit + real tools, tool execution logs, and ongoing commitments.
        """
        if not isinstance(ref, str) or ':' not in ref:
            return {'state': 'invalid', 'tier': 'L4_self_eval', 'kind': '', 'ref': str(ref or ''), 'run_key': '', 'text': ''}
        kind, ref_id = ref.split(':', 1)
        deadline = deadline or _Deadline(max(EVIDENCE_BUDGET_MS, 500))
        state, _fp = self._resolve(kind, ref_id, deadline)
        base = {'state': state, 'tier': 'L4_self_eval', 'kind': kind, 'ref': ref, 'run_key': '', 'text': '', 'objective_kind': ''}
        if state != 'valid':
            return base
        if kind == 'chat':
            row = None
            lookup = getattr(self.profile, '_chat_lookup', None)
            if callable(lookup):
                try:
                    found, status = lookup(ref_id, deadline)
                    if status == 'ok' and isinstance(found, dict):
                        row = found
                except Exception:
                    row = None
            if row is None:
                matches = self._find_jsonl_matches('chat.jsonl', ref_id, ('message_id', 'id'), deadline)
                row = matches[0] if matches else None
            if isinstance(row, dict):
                base['text'] = str(row.get('content') or row.get('text') or '')[:400]
                if str(row.get('role') or '').lower() == 'user':
                    base['tier'] = 'L1_user_feedback'
                    base['run_key'] = f'chat:{ref_id}'
            return base
        if kind == 'tool':
            matches = self._find_jsonl_matches(
                'tools.jsonl', ref_id, ('call_id', 'request_id', 'result_id', 'id'), deadline)
            row = matches[0] if matches else None
            if isinstance(row, dict):
                base['tier'] = 'L2_objective_action'
                base['objective_kind'] = 'tool'
                base['run_key'] = str(row.get('autonomy_run_id') or row.get('session_key') or row.get('request_id') or ref_id)
                base['tool_state'] = str(row.get('state') or '')
                base['text'] = f"tool={row.get('tool', '')} state={row.get('state', '')} {str(row.get('summary') or row.get('result') or '')[:300]}".strip()
            return base
        if kind == 'long_task':
            path = self.role_dir / 'long-task.json'
            try:
                row = json.loads(path.read_text(encoding='utf-8'))
            except Exception:
                row = None
            if isinstance(row, dict) and str(row.get('task_id') or '') == ref_id:
                base['objective_kind'] = 'long_task'
                if str(row.get('status') or '').lower() in ('completed', 'complete', 'done', '完成', '失败', 'failed'):
                    base['tier'] = 'L2_objective_action'
                    base['run_key'] = f'long_task:{ref_id}'
                base['text'] = f"long_task={ref_id} status={row.get('status', '')} {str(row.get('summary') or row.get('goal') or '')[:300]}".strip()
            return base
        if kind == 'ongoing':
            path = self.role_dir / 'learned-context.json'
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except Exception:
                data = None
            ongoing = data.get('ongoing') if isinstance(data, dict) else None
            items = ongoing.get('items') if isinstance(ongoing, dict) else ongoing
            row = next((i for i in (items or ()) if isinstance(i, dict) and str(i.get('id') or '') == ref_id), None)
            if isinstance(row, dict):
                base['objective_kind'] = 'commitment'
                if str(row.get('status') or '').lower() in ('completed', 'complete', 'done', '完成', '失败', 'failed', 'overdue') or row.get('overdue') is True:
                    base['tier'] = 'L2_objective_action'
                    base['run_key'] = f'ongoing:{ref_id}'
                base['text'] = f"ongoing={ref_id} status={row.get('status', '')} overdue={bool(row.get('overdue'))} {str(row.get('text') or '')[:300]}".strip()
            return base
        if kind == 'autonomy':
            matches = self._find_jsonl_matches('autonomy.jsonl', ref_id, ('started_at',), deadline)
            row = matches[0] if matches else None
            if isinstance(row, dict) and self._valid_autonomy_row(row):
                tools = row.get('tools') if isinstance(row.get('tools'), list) else []
                real_tools = [t for t in tools if isinstance(t, dict) and str(t.get('tool') or '').strip()]
                base['text'] = f"autonomy={ref_id} result={row.get('result', '')} {str(row.get('decision') or row.get('summary') or '')[:260]}".strip()
                if real_tools:
                    base['tier'] = 'L2_objective_action'
                    base['objective_kind'] = 'autonomy_tool'
                    base['run_key'] = f'autonomy:{ref_id}'
                    base['ok_tools'] = [t for t in real_tools if t.get('state') == '成功']
                    base['failed_tools'] = [t for t in real_tools if t.get('state') != '成功']
                    tool_desc = '; '.join(f"{t.get('tool')}:{t.get('state')}" for t in real_tools[:6])
                    base['text'] = f"{base['text']} tools=[{tool_desc}]"[:400]
                else:
                    base['tier'] = 'L3_autonomy_reflection'
                    base['run_key'] = f'autonomy:{ref_id}'
            return base
        if kind in ('memory', 'event'):
            path = self._db_path()
            if path.is_file():
                try:
                    conn = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.2)
                    try:
                        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                        mem_ids = []
                        if kind == 'memory':
                            mem_ids = [ref_id]
                            row = conn.execute('SELECT title, body FROM memories WHERE id=?', (ref_id,)).fetchone()
                            if row:
                                base['text'] = f"{row[0] or ''} {row[1] or ''}".strip()[:400]
                        else:
                            ev = conn.execute('SELECT memory_id, title, story FROM events WHERE event_id=?', (ref_id,)).fetchone()
                            if ev:
                                if ev[0]:
                                    mem_ids.append(str(ev[0]))
                                base['text'] = f"{ev[1] or ''} {ev[2] or ''}".strip()[:400]
                            if 'event_sources' in tables:
                                mem_ids.extend(str(r[0]) for r in conn.execute(
                                    'SELECT memory_id FROM event_sources WHERE event_id=?', (ref_id,)) if r[0])
                        has_user = False
                        user_quote = ''
                        for mid in mem_ids[:6]:
                            if 'quotes' in tables:
                                for (quote_text,) in conn.execute(
                                    "SELECT text FROM quotes WHERE memory_id=? "
                                    "AND lower(COALESCE(speaker,'')) IN ('user','lan')",
                                    (mid,),
                                ).fetchall():
                                    has_user = True
                                    user_quote = str(quote_text or '')[:200]
                                    break
                            if has_user:
                                break
                            # A chat source alone does not prove that the cited speaker was the user.
                        if has_user:
                            base['tier'] = 'L1_user_feedback'
                            base['run_key'] = ref
                            base['text'] = (base['text'] + ' | user: ' + user_quote)[:400]
                    finally:
                        conn.close()
                except sqlite3.Error:
                    pass
        return base


class ExperienceHintProvider:
    """Role-isolated P7 provider with deterministic local hybrid matching."""

    _WARM_LOCKS = weakref.WeakValueDictionary()
    _WARM_LOCKS_MUTEX = threading.Lock()
    def __init__(self, cfg, store, *, consolidator, memory=None, profile=None, budget=None):
        if str(getattr(consolidator.cfg, 'id', '')) != str(cfg.id):
            raise ValueError('experience provider role mismatch')
        self.cfg = cfg
        self.store = store
        self.consolidator = consolidator
        self.memory = memory
        self.profile = profile
        self.budget = budget
        self.validator = EvidenceValidator(cfg, store, memory=memory, profile=profile)
        self.feedback = getattr(consolidator, 'feedback_ledger', None) or ExperienceFeedbackLedger(store, cfg.id)
        self.mutex = threading.RLock()
        warm_key = (os.path.normcase(os.path.abspath(str(store.root))), str(cfg.id))
        with self._WARM_LOCKS_MUTEX:
            self._warm_lock = self._WARM_LOCKS.setdefault(warm_key, threading.RLock())
        self._local = threading.local()
        self._candidate_cursor = 0
        self._maintenance_scheduler = None
        self.consolidator.experience_confirmed_callback = self.warm_embeddings

    def settings_path(self):
        return f'{self.cfg.id}/experience-injection.json'

    def settings(self):
        return settings_from(load_persisted(self.store, self.cfg.id))

    def settings_revision(self):
        raw = load_persisted(self.store, self.cfg.id)
        revision = raw.get('_revision')
        return revision if type(revision) is int and revision >= 1 else 1

    def update_settings(self, values, *, expected_revision=None):
        updates, rejected = {}, {}
        for key, value in (values or {}).items():
            checked = _validate_setting(key, value)
            if key not in DEFAULTS:
                rejected[key] = 'unknown'
            elif checked is None:
                rejected[key] = 'invalid'
            elif P7_PAUSED and key == 'enabled':
                rejected[key] = 'paused'
            else:
                updates[key] = checked
        became_enabled = False
        with self.mutex, write_lock(self.store, self.cfg.id):
            raw = load_persisted(self.store, self.cfg.id)
            current = raw.get('_revision')
            current = current if type(current) is int and current >= 1 else 1
            if expected_revision is not None and expected_revision != current:
                return {'ok': False, 'status_code': 409, 'settings_revision': current,
                        'error': '配置已在其他窗口被更新，请刷新后再保存。'}
            became_enabled = (not P7_PAUSED) and updates.get('enabled') is True
            revision = current + 1 if updates else current
            self.store.replace(self.settings_path(), {**settings_from(raw, effective=False), **updates, '_revision': revision})
        if became_enabled:
            self.warm_embeddings()
        return {'ok': True, 'settings': self.settings(), 'settings_revision': revision,
                'updated': updates, 'rejected': rejected, 'persistence_path': self.settings_path()}

    def diagnostics(self):
        return dict(getattr(self._local, 'debug', {}) or {})

    def _set_debug(self, status, **values):
        self._local.debug = {'status': status, **values}

    def confirm(self, candidate_ids):
        ids = [str(item) for item in (candidate_ids or ()) if item]
        if not ids:
            return []
        try:
            return self.consolidator.confirm_experience_candidates(ids)
        except Exception:
            return []

    @staticmethod
    def _valid_vector(vector):
        if not isinstance(vector, (list, tuple)) or not vector:
            return None
        try:
            values = tuple(float(item) for item in vector)
        except (TypeError, ValueError, OverflowError):
            return None
        if not all(math.isfinite(item) for item in values) or not any(values):
            return None
        return values

    @classmethod
    def _cosine(cls, left, right):
        left, right = cls._valid_vector(left), cls._valid_vector(right)
        if not left or not right or len(left) != len(right):
            return None
        # Scale before accumulating to avoid overflowing finite large components.
        left_scale, right_scale = max(map(abs, left)), max(map(abs, right))
        left = tuple(item / left_scale for item in left)
        right = tuple(item / right_scale for item in right)
        dot = math.fsum(a * b for a, b in zip(left, right))
        norm = math.sqrt(math.fsum(item * item for item in left) * math.fsum(item * item for item in right))
        return max(-1.0, min(1.0, dot / norm)) if norm else None

    @staticmethod
    def _trigger_text(row):
        return experience_embedding_text(row)

    def vector_space(self):
        memory = getattr(self.cfg, 'memory', None) or {}
        return _sha(json.dumps([str(memory.get('base_url') or '').strip().rstrip('/'),
                               str(memory.get('model') or 'unknown')], separators=(',', ':')))

    def _cached_candidate_vector(self, row, query_vector=None):
        fingerprint = _sha(self._trigger_text(row))
        model = str((getattr(self.cfg, 'memory', None) or {}).get('model') or 'unknown')
        cached = row.get('trigger_embedding') if isinstance(row.get('trigger_embedding'), dict) else {}
        vector = self._valid_vector(cached.get('vector'))
        if (vector and cached.get('fingerprint') == fingerprint and cached.get('model') == model
                and cached.get('vector_space') == self.vector_space()
                and type(cached.get('dimension')) is int and cached['dimension'] == len(vector)
                and (query_vector is None or len(vector) == len(query_vector))):
            return vector
        return None

    def warm_embeddings(self, candidate_ids=None):
        if not self.settings()['enabled']:
            return 0
        # Separate from the settings mutex: never hold the Brain write lock during I/O.
        with self._warm_lock:
            return self._warm_embeddings(candidate_ids)

    def start(self):
        if P7_PAUSED:
            return
        from veil.brain.background_tick import PeriodicBackgroundTick
        if self._maintenance_scheduler is None:
            self._maintenance_scheduler = PeriodicBackgroundTick(
                f'{self.cfg.id}-p7-vector-maintenance', 900, self.maintain_vectors)
        self._maintenance_scheduler.start()

    def stop(self):
        if self._maintenance_scheduler is not None:
            self._maintenance_scheduler.stop()

    def maintain_vectors(self, stopped=lambda: False):
        """Refresh changed HEAD/candidate vectors off the chat path while P7 is enabled."""
        if stopped() or not self.settings()['enabled']:
            return 0
        with self._warm_lock:
            return self._warm_embeddings()

    def _warm_embeddings(self, candidate_ids=None):
        """Build missing candidate vectors only at explicit enable/confirm boundaries."""
        if not self.settings()['enabled']:
            return 0
        wanted = {str(item) for item in (candidate_ids or ()) if item}
        if isinstance(candidate_ids, str):
            wanted = {candidate_ids}
        embedder_factory = getattr(self.memory, 'embedder', None)
        if not callable(embedder_factory):
            return 0
        try:
            rows = self.consolidator.query_experience_candidates(
                situation='', statuses=('confirmed', 'uncertain'), semantic_pool=True)
            embedder = embedder_factory()
        except Exception:
            return 0
        model = str((getattr(self.cfg, 'memory', None) or {}).get('model') or 'unknown')
        built = 0
        vector_space = self.vector_space()
        for row in rows:
            if wanted and str(row.get('id') or '') not in wanted:
                continue
            text = self._trigger_text(row)
            fingerprint = _sha(text)
            if self._cached_candidate_vector(row) is not None:
                continue
            reservation = None
            try:
                tokens = max(512, len(text.encode('utf-8')))
                rate = Decimal(str((getattr(self.cfg, 'memory', None) or {}).get(
                    'input_cny_per_million', 0) or 0))
                if self.budget is not None:
                    reservation = self.budget.estimate(self.cfg.id, model, tokens, rate)
                method = getattr(embedder, 'embed', None)
                vector = method(text) if callable(method) else embedder(text)
                if reservation is not None:
                    reported = getattr(embedder, 'usage_tokens', None)
                    amount = (Decimal(reported) * rate / Decimal(1_000_000)
                              if type(reported) is int and reported > 0 else reservation[1])
                    if amount > reservation[1]:
                        amount = reservation[1]
                    self.budget.settle_estimate(
                        reservation, accounting='p7-candidate-embedding',
                        settled_amount=amount,
                        usage_tokens=reported if type(reported) is int and reported > 0 else None)
                vector = self._valid_vector(vector)
                if vector is None:
                    continue
                if self.consolidator.cache_experience_embedding(
                        row.get('id'), fingerprint=fingerprint, model=model, vector=vector,
                        vector_space=vector_space):
                    built += 1
            except Exception:
                if reservation is not None:
                    try:
                        self.budget.settle_estimate(
                            reservation, accounting='p7-candidate-embedding-unknown-usage')
                    except Exception:
                        pass
                continue
        return built

    @staticmethod
    def _is_suspended(row):
        verification = row.get('verification') if isinstance(row.get('verification'), dict) else {}
        until = str(verification.get('suspension_until') or '').strip()
        if not until:
            return False
        if until.endswith('Z'):
            until = until[:-1] + '+00:00'
        try:
            until_dt = datetime.fromisoformat(until)
            if until_dt.tzinfo is None:
                until_dt = until_dt.replace(tzinfo=timezone.utc)
            return until_dt > datetime.now(timezone.utc)
        except ValueError:
            return False

    def __call__(self, situation):
        envelope = SituationEnvelope.from_value(situation)
        values = self.settings()
        self._set_debug('empty', selected=0, dropped=[])
        if not values['enabled']:
            self._set_debug('disabled', selected=0, dropped=[])
            return []
        if envelope.entry_mode in ('glance', 'codex_watch'):
            self._set_debug('skipped_entry_mode', selected=0, dropped=[])
            return []
        if envelope.entry_mode == 'autonomy' and not values['allow_in_autonomy']:
            self._set_debug('skipped_entry_mode', selected=0, dropped=[])
            return []
        if envelope.entry_mode == 'tool_step' and not values['allow_tool_step_recheck']:
            self._set_debug('skipped_entry_mode', selected=0, dropped=[])
            return []
        if not str(envelope.text or '').strip():
            self._set_debug('no_match', selected=0, dropped=['empty'])
            return []
        tokens = _lexical_tokens(envelope.text)
        evidence_deadline = _Deadline(EVIDENCE_BUDGET_MS)
        pool, offset, exhausted = [], self._candidate_cursor, False
        while len(pool) < 2048:
            batch = self.consolidator.query_experience_candidates(
                situation='', statuses=('confirmed', 'uncertain'), semantic_pool=True,
                limit=256, semantic_offset=offset,
            )
            if not batch:
                exhausted = True
                break
            if len(batch) > 256:  # Compatible with test/legacy consolidators that ignore paging.
                pool = list(batch[:2048])
                exhausted = len(batch) <= 2048
                break
            pool.extend(batch)
            offset += len(batch)
            if len(batch) < 256:
                exhausted = True
                break
        self._candidate_cursor = 0 if exhausted else offset
        scored, dropped, score_debug = [], [], {}
        for row in pool:
            if self._is_suspended(row):
                dropped.append((row.get('id'), 'suspended'))
                continue
            candidate_tokens = _lexical_tokens(
                f"{row.get('trigger_condition', '')} {row.get('guidance', '')}")
            overlap = len(tokens & candidate_tokens)
            lexical = min(1.0, overlap / 2.0)
            vector = self._cached_candidate_vector(row, envelope.query_vector)
            semantic = self._cosine(envelope.query_vector, vector)
            if semantic is None:
                trigger_tokens = _lexical_tokens(str(row.get('trigger_condition') or ''))
                trigger_overlap = len(tokens & trigger_tokens)
                if trigger_overlap < 2 or trigger_overlap / max(1, len(trigger_tokens)) < 0.6:
                    dropped.append((row.get('id'), 'threshold'))
                    continue
                total = lexical
                score_debug[str(row.get('id') or '')] = {
                    'match_score': round(total, 6),
                    'match_channels': {'semantic': semantic, 'lexical': lexical},
                }
            else:
                total = 0.8 * semantic + 0.2 * lexical
                score_debug[str(row.get('id') or '')] = {
                    'match_score': round(total, 6),
                    'match_channels': {'semantic': semantic, 'lexical': lexical},
                }
                if semantic < 0.36 or total < 0.42:
                    dropped.append((row.get('id'), 'threshold'))
                    continue
            row = dict(row)
            row['match_score'] = round(total, 6)
            row['match_channels'] = {'semantic': semantic, 'lexical': lexical}
            scored.append((total, row))
        resolved = sorted(scored, key=lambda item: item[0], reverse=True)
        remaining = (envelope.tool_context or {}).get('remaining_items')
        item_limit = min(values['max_items'], remaining) if type(remaining) is int and remaining >= 0 else values['max_items']
        selected = []
        for _score, row in resolved:
            if len(selected) >= item_limit or evidence_deadline.expired():
                break
            evidence_state = self.validator.validate(row, deadline=evidence_deadline)
            if evidence_state not in ('valid', 'partial_stale'):
                dropped.append((row.get('id'), 'evidence_' + evidence_state))
                continue
            row['evidence_state'] = evidence_state
            selected.append(row)
        def candidate_debug(selected_rows):
            reasons = {}
            for cid, reason in dropped:
                reasons.setdefault(str(cid), []).append(str(reason))
            score_map = {**score_debug, **{str(row.get('id')): row for _score, row in scored}}
            chosen = {str(row.get('id')) for row in selected_rows}
            rows = []
            for row in pool:
                cid = str(row.get('id') or '')
                scored_row = score_map.get(cid) or row
                if cid in chosen:
                    decision = 'selected'
                elif cid in reasons:
                    decision = 'filtered'
                else:
                    decision = 'budget_or_conflict'
                rows.append({
                    'id': cid,
                    'score': scored_row.get('match_score'),
                    'channels': scored_row.get('match_channels') or {},
                    'decision': decision,
                    'reasons': reasons.get(cid, []),
                    'evidence_state': scored_row.get('evidence_state', ''),
                })
                if len(rows) >= 40:
                    break
            return rows, len(pool) > len(rows)

        if not selected:
            debug_rows, truncated = candidate_debug(selected)
            self._set_debug('no_match', selected=0, dropped=dropped,
                            candidate_pool=len(pool), candidates=debug_rows,
                            candidates_truncated=truncated, item_limit=item_limit)
            return []
        allowed = set(self.confirm([row.get('id') for row in selected]))
        with self.mutex:
            selected = [row for row in selected if row.get('id') in allowed]
        debug_rows, truncated = candidate_debug(selected)
        self._set_debug('matched' if selected else 'no_match', selected=len(selected), dropped=dropped,
                        ids=[row.get('id') for row in selected],
                        candidate_pool=len(pool), candidates=debug_rows,
                        candidates_truncated=truncated, item_limit=item_limit)
        return selected
