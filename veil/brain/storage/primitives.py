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

MERGED_MEMORY_LIMIT_BYTES = 48 * 1024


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

SOURCE_REF = re.compile(r'^(?:(?:chat|memory|event|long_task):[A-Za-z0-9_-]{1,100}|autonomy:[A-Za-z0-9_.:+-]{1,120})$')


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
        edited = record_time(row['lan_edited'])
        saved = record_time(event.get('last_story_at') or event.get('updated_at'))
        if all_panel_edits or event.get('story_source') == 'panel' or not edited or not saved or edited.astimezone() >= saved.astimezone():
            return 'edited'
    return None


def normalize_paragraphs(text):
    return '\n\n'.join(line for block in re.split(r'\r?\n\s*\r?\n', (text or '').strip())
                       if (line := ' '.join(block.split())))


def direct_source_key(source, text):
    if not source or not text:
        return ''
    origin = (source.get('message_ids'), source.get('activity_ids') or source.get('activity_id'))
    if not any(origin):
        origin = source.get('run_id')
    return 'direct:' + json_fingerprint([origin, source.get('version'), ' '.join(text.split())]) if origin else ''


def render_stage(stage):
    when = record_time(stage.get('at'))
    stamp = '（日期未知）' if stage.get('at_known') is False else (when.strftime('%m-%d %H:%M') if when else '')
    line = f'{stamp} {stage.get("text") or ""}'.strip()
    if stage.get('interpretation'):
        line += f'（当时理解：{stage["interpretation"]}）'
    return line


def render_stages(stages):
    return '\n\n'.join(line for stage in stages if (line := render_stage(stage)))


# ---------- Legacy experience ledger identifier ----------

REVIEW_LEDGER = 'experience-memory.jsonl'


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
    why_remembered TEXT, meaning TEXT, source_tool TEXT,
    is_hidden INTEGER NOT NULL DEFAULT 0, is_tombstone INTEGER NOT NULL DEFAULT 0,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    erasure_mode TEXT, deleted_at TEXT, pinned INTEGER, protected INTEGER, anchor INTEGER,
    dont_surface INTEGER, digested INTEGER, resolved INTEGER, first_of_kind INTEGER,
    extra_json TEXT NOT NULL DEFAULT '{}', vector_state TEXT NOT NULL DEFAULT 'ready');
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
    vector_sha256 TEXT NOT NULL, updated_at TEXT, content_hash TEXT);
CREATE TABLE events(
    event_id TEXT PRIMARY KEY, memory_id TEXT, source_count INTEGER NOT NULL DEFAULT 0,
    story TEXT, title TEXT, status TEXT, first_at TEXT, last_at TEXT, story_source TEXT,
    confidence REAL, approved INTEGER, created_at TEXT, updated_at TEXT, related_events_json TEXT,
    previous_events_json TEXT, source_parts_json TEXT, sources_json TEXT, payload_json TEXT,
    import_baseline INTEGER, import_signature TEXT);
CREATE TABLE event_sources(event_id TEXT NOT NULL, ord INTEGER NOT NULL, memory_id TEXT, part TEXT,
    PRIMARY KEY(event_id, ord));
CREATE TABLE event_stages(
    stage_id TEXT PRIMARY KEY, event_id TEXT, at TEXT, state TEXT,
    text TEXT, facts_json TEXT, ord INTEGER, payload_json TEXT);
CREATE TABLE event_ledger(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    source_file TEXT NOT NULL,
    source_seq INTEGER,
    at TEXT, event_id TEXT, stage_id TEXT, memory_id TEXT,
    payload_json TEXT NOT NULL);
CREATE UNIQUE INDEX event_ledger_source
    ON event_ledger(source_file, source_seq) WHERE source_seq IS NOT NULL;
CREATE INDEX event_ledger_kind
    ON event_ledger(kind, ledger_seq, id);
CREATE INDEX event_ledger_event ON event_ledger(event_id);
CREATE INDEX event_ledger_stage ON event_ledger(stage_id) WHERE kind='stage-evidence';
CREATE TABLE event_state(
    key TEXT PRIMARY KEY, payload_json TEXT NOT NULL, updated_at TEXT);
CREATE TABLE tombstones(memory_id TEXT PRIMARY KEY, deleted_at TEXT, reason_hash TEXT);
CREATE TABLE delete_requests(request_id TEXT PRIMARY KEY, memory_id TEXT, reason TEXT, status TEXT, created_at TEXT, raw_json TEXT);
CREATE TABLE write_journal(seq INTEGER PRIMARY KEY, time TEXT, operation TEXT, memory_id TEXT, detail_json TEXT, status TEXT);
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


def table_fingerprints(connection, tables=DIGEST_TABLES):
    fingerprints = {}
    for table in tables:
        digest = hashlib.sha256()
        if columns := _digest_columns(connection, table):
            _digest_table(connection, table, columns, digest.update)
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


def event_title(text):
    text = ' '.join((text or '').split())
    for idx, ch in enumerate(text):
        if ch in '。！？.!?' and idx >= 4:
            return text[:min(idx + 1, 100)]
    return text[:60]
