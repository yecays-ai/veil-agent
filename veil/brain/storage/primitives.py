"""Pure data, date, text, schema, digest, and lifecycle primitives for VEIL Brain.

This is Layer 0 of veil/brain: stdlib-only, zero upward imports into recall,
learning, events, API, or runtime modules.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re


# ---------- JSON, hashing & frontmatter ----------

def json_load(value, default):
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        return default
    return default if parsed is None else parsed


def load_json_dict(path, default=None):
    """Read a JSON object from disk, returning `default` (None or {}) on missing/invalid data."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default
    return data if isinstance(data, dict) else default


def parse_json_object(output):
    """Read a complete JSON object, never an example embedded in prose."""
    if not isinstance(output, str):
        return None
    text = output.strip()
    if text.startswith('```') and text.endswith('```'):
        text = text.partition('\n')[2][:-3]
    value = json_load(text, None)
    return value if isinstance(value, dict) else None


def sha256_hex(value):
    data = value.encode('utf-8') if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def json_fingerprint(payload):
    return sha256_hex(json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii'))


def memory_edit_revision(body, title, why_remembered):
    return 'v2:' + sha256_hex(json.dumps([body or '', title or '', why_remembered or ''],
                                         ensure_ascii=False))


def card_revision(row):
    return memory_edit_revision(row.get('body'), row.get('title'), row.get('why_remembered'))


def _unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            return json.loads(value)
        except ValueError:
            return value[1:-1]
    return value


def split_frontmatter(raw):
    if not isinstance(raw, str):
        return None
    bom, text = ('\ufeff', raw[1:]) if raw.startswith('\ufeff') else ('', raw)
    first, newline, rest = text.partition('\n')
    if not newline or first.strip() != '---':
        return None
    lines = rest.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        if line.strip() == '---':
            return bom, first + newline, ''.join(lines[:idx]), line, ''.join(lines[idx + 1:])
    return None


def parse_frontmatter(raw):
    """Decode the same header boundaries used by the writer, including legacy BOMs."""
    parts = split_frontmatter(raw)
    if parts is None:
        return {}, raw
    meta, key = {}, None
    for line in parts[2].splitlines():
        if not line.strip():
            continue
        if not line[:1].isspace() and not line.startswith('- '):
            key, _, value = line.partition(':')
            key = key.strip()
            meta[key] = value.strip() or []
        elif key is None:
            continue
        elif line.lstrip().startswith('- ') and isinstance(meta[key], list):
            meta[key].append(_unquote(line.lstrip()[2:]))
        elif isinstance(meta[key], str):
            # A long scalar wrapped onto indented continuation lines.
            meta[key] += ' ' + line.strip()
    for name, value in meta.items():
        if (name not in ('title', 'name', 'why_remembered') and isinstance(value, str)
                and value.startswith('[') and value.endswith(']')):
            meta[name] = [_unquote(item) for item in value[1:-1].split(',') if item.strip()]
        elif isinstance(value, str):
            meta[name] = _unquote(value)
    return meta, parts[-1]


# ---------- Date & timestamp parsing / ordering ----------

def record_time(value):
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def aware_record_time(value):
    stamp = record_time(value)
    return stamp if stamp is not None and stamp.tzinfo is not None else None


def event_clock_time(value):
    stamp = value if isinstance(value, datetime) else record_time(value.strip() if isinstance(value, str) else value)
    return stamp.replace(tzinfo=timezone.utc) if stamp is not None and stamp.tzinfo is None else stamp


def record_wall_time(value):
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    for candidate in (s, s[:19], s[:10]):
        if stamp := record_time(candidate):
            return stamp.replace(tzinfo=None)
    return None


def created_key(created):
    """Order dates and timestamps on the same UTC scale, keeping unreadable values last."""
    stamp = event_clock_time(created) if isinstance(created, str) else None
    return (0, stamp.timestamp(), '') if stamp else (1, 0.0, str(created))


# ---------- Source references and text ----------

SOURCE_REF = re.compile(r'^(chat|memory|event|long_task):[A-Za-z0-9_-]{1,100}$')


def short_text(value, limit):
    text = ' '.join(str(value or '').split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def norm_text(value):
    return ' '.join(str(value or '').split()).strip().lower()


# ---------- Shared visibility & event lifecycle predicates ----------

ACTIVE_BUCKETS = ('dynamic', 'permanent')
LIVE_CARD_SQL = f"m.bucket IN {ACTIVE_BUCKETS} AND m.type IS NOT 'archived' AND NOT m.is_deleted AND NOT m.is_tombstone"
ACTIVE_MEMORY_SQL = LIVE_CARD_SQL + " AND NOT EXISTS (SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending')"
LOOKUP_TYPES = (*ACTIVE_BUCKETS, 'note', 'feel')

CLOSED_FINISHED = 'finished'
CLOSED_EMPTIED = 'emptied'
_CLOSED_FIELDS = ('closed_at', 'closed_reason', 'closed_why')


def recall_visible(row):
    """Shared lifecycle rule for active, recallable memory rows."""
    return bool(row and not row.get('is_deleted') and not row.get('is_tombstone')
                and not row.get('delete_pending') and row.get('bucket') in ACTIVE_BUCKETS
                and row.get('type') != 'archived')


def archived_card(row):
    return bool(row and row.get('bucket') == 'archive' and not row.get('is_deleted')
                and not row.get('is_tombstone') and not row.get('delete_pending'))


def public_memory_visible(row):
    """Explicit lookup rule: recall-visible, not hidden, and a public lookup type."""
    return (recall_visible(row) and not row.get('is_hidden')
            and (row.get('type') or row['bucket']).casefold() in LOOKUP_TYPES)


def current_event_sql(status='status', reason="json_extract(payload_json,'$.closed_reason')"):
    return f"{status} IS NOT 'merged' AND ({status} IS NOT 'closed' OR {reason}='finished')"


def is_finished(event):
    return bool(event) and event.get('status') == 'closed' and event.get('closed_reason') == CLOSED_FINISHED


def is_retired(event):
    """Merged away or closed because its stages moved elsewhere."""
    return bool(event) and (event.get('status') == 'merged'
                            or (event.get('status') == 'closed' and not is_finished(event)))


def reopened(event, **fields):
    row = {key: value for key, value in event.items() if key not in _CLOSED_FIELDS}
    row.update(fields)
    row['status'] = 'open'
    return row


def event_edit_state(row, event, *, all_panel_edits=False):
    if not recall_visible(row):
        return 'unknown'
    if row['locked']:
        return 'locked'
    if event is not None and row['lan_edited']:
        edited, saved = record_time(row['lan_edited']), record_time(event.get('last_story_at'))
        if all_panel_edits or not edited or not saved or edited.astimezone() > saved.astimezone():
            return 'edited'
    return None


def normalize_paragraphs(text):
    return '\n\n'.join(line for block in re.split(r'\r?\n\s*\r?\n', (text or '').strip())
                       if (line := ' '.join(block.split())))


def narrative_parts(text, limit):
    """Prefer paragraphs, then sentence endings. Keep chat offsets stable across restarts."""
    parts, start = [], 0
    while len(text) - start > limit:
        end = start + limit
        cut = text.rfind('\n', start, end) + 1
        if cut <= start:
            cut = max(text.rfind(mark, start, end + 1) + 1 for mark in '。！？.!?')
            if cut - start < max(1, limit // 3):
                cut = end
        parts.append(text[start:cut].rstrip())
        start = cut
    if start < len(text):
        parts.append(text[start:])
    return parts


def story_projection(story, limit):
    text = normalize_paragraphs(story)
    if limit <= 0:
        return text
    limit = max(120, limit)
    if len(text) > limit:
        head = int(limit * 0.65)
        text = text[:head].rstrip() + ' … ' + text[-(limit - head - 3):].lstrip()
    return text[:limit]


# ---------- Legacy experience review ledger identifiers ----------

REVIEW_LEDGER = 'experience-memory.jsonl'
FAILURE_LEDGER = 'experience-memory-failures.jsonl'
REVIEW_ARCHIVE_PREFIX = 'experience-reviews-'


def review_slots(row):
    for index, item in enumerate(row.get('items') or ()):
        if not isinstance(item, dict):
            yield index, item
            continue
        kind = item.get('kind') or ('update' if row.get('memory_id') else 'entry')
        ref = item.get('ref') or f"{row.get('time') or ''}:{index}"
        item = dict(item, ref=str(ref))
        if kind == 'entry':
            item.setdefault('entry_index', index)
        yield index, item


def legacy_failure_ref(row):
    """Exact identifier used by older experience-recovery receipts."""
    draft = hashlib.sha1(str(row.get('draft') or '').encode()).hexdigest()
    fields = [str(row.get(k)) for k in ('time', 'stage', 'source_key', 'ref', 'id', 'title')]
    return 'legacy:' + hashlib.sha1('\0'.join([*fields, draft]).encode()).hexdigest()[:16]


# ---------- Canonical SQLite schema & content digest ----------

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE memories(
    id TEXT PRIMARY KEY, bucket TEXT NOT NULL, file_rel TEXT NOT NULL,
    title TEXT, name TEXT, body TEXT NOT NULL, body_sha256 TEXT NOT NULL,
    raw_markdown TEXT NOT NULL, raw_sha256 TEXT NOT NULL,
    frontmatter_raw TEXT NOT NULL, frontmatter_json TEXT NOT NULL,
    created TEXT, last_active TEXT, type TEXT, importance INTEGER, valence REAL, arousal REAL,
    domain_json TEXT, tags_json TEXT,
    why_remembered TEXT, meaning TEXT, source_tool TEXT, triggered_by TEXT,
    is_hidden INTEGER NOT NULL DEFAULT 0, is_tombstone INTEGER NOT NULL DEFAULT 0,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    erasure_mode TEXT, deleted_at TEXT, pinned INTEGER, protected INTEGER, anchor INTEGER,
    dont_surface INTEGER, digested INTEGER, resolved INTEGER, first_of_kind INTEGER,
    extra_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE versions(
    seq INTEGER PRIMARY KEY, memory_id TEXT NOT NULL, time TEXT, operation_reason TEXT,
    why_remembered TEXT, fields_json TEXT, old_content TEXT, old_sha256 TEXT, source_index INTEGER);
CREATE INDEX versions_memory_time ON versions(memory_id,time);
CREATE TABLE sidecar_events(
    seq INTEGER PRIMARY KEY, memory_id TEXT, kind TEXT, time TEXT, to_id TEXT, via TEXT,
    raw_json TEXT);
CREATE INDEX sidecar_memory ON sidecar_events(memory_id);
CREATE TABLE sidecar_state(
    memory_id TEXT PRIMARY KEY, locked INTEGER NOT NULL DEFAULT 0, lan_edited TEXT,
    peter_after_lan TEXT, links_json TEXT NOT NULL, sources_json TEXT NOT NULL, merged_into TEXT);
CREATE TABLE relations(
    memory_id TEXT NOT NULL, ord INTEGER NOT NULL, target_id TEXT, type TEXT, score REAL,
    status TEXT, auto INTEGER, label TEXT, PRIMARY KEY(memory_id, ord));
CREATE TABLE sources(
    memory_id TEXT NOT NULL, ord INTEGER NOT NULL, kind TEXT, ref TEXT, status TEXT,
    ranges_json TEXT, PRIMARY KEY(memory_id, ord));
CREATE TABLE quotes(
    memory_id TEXT NOT NULL, ord INTEGER NOT NULL, speaker TEXT, text TEXT,
    PRIMARY KEY(memory_id, ord));
CREATE TABLE vectors(
    memory_id TEXT PRIMARY KEY, dim INTEGER NOT NULL, vector BLOB NOT NULL,
    vector_sha256 TEXT NOT NULL, updated_at TEXT, content_hash TEXT, meaning_dim INTEGER,
    meaning_vector BLOB, meaning_sha256 TEXT);
CREATE TABLE events(event_id TEXT PRIMARY KEY, memory_id TEXT, source_count INTEGER NOT NULL DEFAULT 0);
CREATE TABLE event_sources(event_id TEXT NOT NULL, ord INTEGER NOT NULL, memory_id TEXT, part TEXT,
    PRIMARY KEY(event_id, ord));
CREATE TABLE event_stages(stage_id TEXT PRIMARY KEY, event_id TEXT, at TEXT, state TEXT);
"""

DIGEST_TABLES = (
    'memories', 'versions', 'sidecar_events', 'sidecar_state', 'relations',
    'sources', 'quotes', 'vectors', 'events', 'event_sources', 'event_stages',
    'event_ledger', 'event_ledger_imports', 'event_state', 'tombstones',
    'delete_requests', 'experience_recoveries',
)


def _json_default(value):
    if isinstance(value, bytes):
        return {'hex': value.hex()}
    return str(value)


def _digest_columns(connection, table):
    return [row[1] for row in connection.execute('PRAGMA table_info(%s)' % table)]


def _digest_table(connection, table, columns, update):
    # Preserve the historical JSON bytes, field order and complete row coverage.
    encode = json.JSONEncoder(ensure_ascii=False, default=_json_default, separators=(',', ':')).encode
    update(encode([table, columns]).encode('utf-8')[:-1] + b',[')
    rows = connection.execute('SELECT * FROM %s ORDER BY %s' % (table, ', '.join(columns)))
    separator = b''
    for row in rows:
        update(separator + encode(tuple(row)).encode('utf-8'))
        separator = b','
    update(b']]')


def canonical_digest(connection):
    """Legacy single fingerprint, checked before migrating its trusted baseline."""
    digest = hashlib.sha256(b'[')
    separator = b''
    for table in DIGEST_TABLES:
        if columns := _digest_columns(connection, table):
            digest.update(separator)
            _digest_table(connection, table, columns, digest.update)
            separator = b','
    digest.update(b']')
    return digest.hexdigest()


def table_fingerprints(connection, tables=DIGEST_TABLES, *, legacy=None):
    fingerprints = {}
    separator = b''
    for table in tables:
        digest = hashlib.sha256()
        if columns := _digest_columns(connection, table):
            if legacy is None:
                _digest_table(connection, table, columns, digest.update)
            else:
                legacy.update(separator)

                def update(chunk):
                    legacy.update(chunk)
                    digest.update(chunk)

                _digest_table(connection, table, columns, update)
                separator = b','
        else:
            digest.update(b'null')
        fingerprints[table] = digest.hexdigest()
    return fingerprints


def digest_matches(connection, recorded):
    if not recorded:
        return False
    actual = (json.dumps(table_fingerprints(connection), sort_keys=True)
              if recorded.startswith('{') else canonical_digest(connection))
    return actual == recorded
