"""Store event stories, stages, sources and provenance in Brain."""
from __future__ import annotations

import json
from os.path import commonprefix

from veil.brain.storage.primitives import (
    ACTIVE_MEMORY_SQL,
    current_event_sql,
    event_clock_time,
    parse_frontmatter,
    record_time,
    render_stages,
)

SCHEMA_VERSION = 5

# Ledger paths map to SQLite. Preserve row order and intentional duplicates.
EVENT_LEDGER_FILES = {
    'stage-evidence.jsonl': 'stage-evidence',
    'event-versions.jsonl': 'event-version',
    'event-review.jsonl': 'event-review',
    'event-ops.jsonl': 'event-op',
    'event-projections.jsonl': 'event-projection',
    'event-revisions.jsonl': 'event-revision',
    'event-dream-report.jsonl': 'event-dream-report',
}
EVENT_STATE_FILE = 'event-dream.json'
EVENT_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_ledger(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_seq INTEGER NOT NULL,
    kind TEXT NOT NULL,
    source_file TEXT NOT NULL,
    source_seq INTEGER,
    at TEXT, event_id TEXT, stage_id TEXT, memory_id TEXT,
    payload_json TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS event_ledger_source
    ON event_ledger(source_file, source_seq) WHERE source_seq IS NOT NULL;
CREATE INDEX IF NOT EXISTS event_ledger_kind
    ON event_ledger(kind, ledger_seq, id);
CREATE INDEX IF NOT EXISTS event_ledger_event ON event_ledger(event_id);
CREATE INDEX IF NOT EXISTS event_ledger_stage ON event_ledger(stage_id) WHERE kind='stage-evidence';
CREATE TABLE IF NOT EXISTS event_ledger_imports(
    source_file TEXT PRIMARY KEY, sha256 TEXT NOT NULL,
    row_count INTEGER NOT NULL, completed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS event_state(
    key TEXT PRIMARY KEY, payload_json TEXT NOT NULL, updated_at TEXT);
"""

EVENT_COLUMNS = {
    'story': 'TEXT', 'title': 'TEXT', 'status': 'TEXT', 'first_at': 'TEXT',
    'last_at': 'TEXT', 'story_source': 'TEXT', 'confidence': 'REAL', 'approved': 'INTEGER',
    'created_at': 'TEXT', 'updated_at': 'TEXT', 'related_events_json': 'TEXT',
    'previous_events_json': 'TEXT', 'source_parts_json': 'TEXT', 'sources_json': 'TEXT',
    'payload_json': 'TEXT', 'import_baseline': 'INTEGER', 'import_signature': 'TEXT',
}
STAGE_COLUMNS = {'text': 'TEXT', 'facts_json': 'TEXT', 'ord': 'INTEGER', 'payload_json': 'TEXT'}


# Stage citations follow the stage, even when the event printed in an imported receipt is stale.
# Event-level or orphaned historical citations retain their recorded event.
STAGE_EVIDENCE = """(
    SELECT l.id,l.ledger_seq,l.stage_id,l.payload_json,s.event_id,e.memory_id FROM event_stages s
    JOIN event_ledger l ON l.stage_id=s.stage_id LEFT JOIN events e ON e.event_id=s.event_id
    WHERE l.kind='stage-evidence' AND s.state='committed' UNION ALL
    SELECT l.id,l.ledger_seq,l.stage_id,l.payload_json,l.event_id,coalesce(l.memory_id,e.memory_id)
    FROM event_ledger l LEFT JOIN events e ON e.event_id=l.event_id
    WHERE l.kind='stage-evidence' AND NOT EXISTS (SELECT 1 FROM event_stages s WHERE s.stage_id=l.stage_id)
)"""

EVENT_FIELDS = ('event_id', 'memory_id', *(k for k in EVENT_COLUMNS if k != 'payload_json'))
_EVENT_KEYS = tuple(k.removesuffix('_json') for k in EVENT_FIELDS)
STAGE_FIELDS = ('stage_id', 'event_id', 'at', 'state', 'text', 'facts_json')
_ARRAY_KEYS = {'related_events', 'previous_events', 'source_parts', 'sources', 'facts'}
_STAGE_KEYS = tuple(k.removesuffix('_json') for k in STAGE_FIELDS)
_BOOL_KEYS = {'approved', 'import_baseline'}


NATIVE_EVENT_FIELDS_KEY = 'event_native_fields_v1'


def legacy_event_value(column, alias=''):
    field = column.removesuffix('_json')
    types = ("'object','array'" if field in _ARRAY_KEYS else "'true','false','integer'" if field in _BOOL_KEYS
             else "'real','integer'" if column == 'confidence' else "'text'")
    raw = f'{alias}payload_json'
    return (f"CASE WHEN json_valid({raw}) THEN CASE WHEN json_type({raw},'$.{field}') IN ({types}) "
            f"THEN json_extract({raw},'$.{field}') END END")


def event_columns(connection, cols=None, *, has_meta=True):
    """The current database reads native columns. Only unmigrated files need fallback SQL."""
    native = has_meta and connection.execute('SELECT 1 FROM meta WHERE key=?',
                                             (NATIVE_EVENT_FIELDS_KEY,)).fetchone()

    def field(column, alias=''):
        value = f'{alias}{column}' if cols is None or column in cols else 'NULL'
        if native or column in ('event_id', 'memory_id') or (cols is not None and 'payload_json' not in cols):
            return value
        return f'COALESCE({value},{legacy_event_value(column, alias)})'

    return field


def _columns(connection, table):
    return {row[1] for row in connection.execute('PRAGMA table_info(%s)' % table)}


def ensure_schema(connection, *, commit=True):
    """Upgrade existing event tables on open."""
    for table, columns in (('events', EVENT_COLUMNS), ('event_stages', STAGE_COLUMNS)):
        existing = _columns(connection, table)
        for name, kind in columns.items():
            if name not in existing:
                connection.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, name, kind))
    for statement in EVENT_LEDGER_SCHEMA.split(';'):
        if statement.strip():
            connection.execute(statement)
    connection.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                       (str(SCHEMA_VERSION),))
    if commit:
        connection.commit()


def _as_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True) if value is not None else None


def _native_row(keys, values, payload, *, required=()):
    for key, val in zip(keys, values):
        if val is not None:
            payload[key] = json.loads(val) if key in _ARRAY_KEYS else bool(val) if key in _BOOL_KEYS else val
        elif key in required or key in payload:
            payload[key] = None
    return payload


def append_ledger(connection, kind, row, *, source_file='__live__', source_seq=None,
                  ledger_seq=None):
    """Retain imported rows verbatim; live stage citations store their owner only in columns."""
    stage_id = row.get('stage_id')
    payload = (row if source_seq is not None or kind != 'stage-evidence' or not stage_id
               else {k: v for k, v in row.items() if k != 'stage_id'})
    connection.execute(
        'INSERT INTO event_ledger(ledger_seq,kind,source_file,source_seq,at,event_id,stage_id,memory_id,payload_json) '
        'VALUES(COALESCE(?,(SELECT COALESCE(MAX(ledger_seq),-1)+1 FROM event_ledger WHERE kind=?)),?,?,?,?,?,?,?,?)',
        (ledger_seq, kind, kind, source_file, source_seq, row.get('at') or row.get('time'),
         row.get('event_id'), stage_id, row.get('memory_id'), _as_json(payload)))


def chat_revisions(connection, event_ids, *, cards=(), event_payload=True):
    """A rephrasing retains the chat evidence boundary; rolling back to earlier prose removes later boundaries."""
    boundary = """
            AND (json_extract(ev.payload_json,'$.revision_id') IS NOT NULL
                OR (ev.story_source='tidy' AND json_extract(payload_json,'$.state')='done'))
            AND id<=COALESCE((SELECT max(active.id) FROM event_ledger active WHERE active.event_id=e.value
                AND active.kind='event-revision' AND json_extract(active.payload_json,'$.revision_id')=
                    json_extract(ev.payload_json,'$.revision_id')),id)
    """ if event_payload else ''
    rows = connection.execute(f"""
        SELECT r.event_id,r.id,r.payload_json FROM json_each(?) e
        JOIN events ev ON ev.event_id=e.value JOIN event_ledger r ON r.id=(
            SELECT id FROM event_ledger WHERE event_id=e.value AND kind='event-revision'
            AND json_valid(payload_json) AND json_extract(payload_json,'$.state') IN ('done','superseded')
            AND json_array_length(payload_json,'$.source.message_ids')>0{boundary}
            ORDER BY json_extract(payload_json,'$.state')='done' DESC,id DESC LIMIT 1)
    """, (_as_json(list(event_ids)),))
    revisions = {eid: dict(json.loads(raw), ledger_id=seq) for eid, seq, raw in rows}
    for row in revisions.values():
        if row['state'] == 'superseded':
            row['source'] = {}  # Keep the boundary, never reactivate earlier evidence.
    if cards:
        for mid, raw in connection.execute("""
                SELECT memory_id,payload_json FROM event_ledger WHERE kind='event-revision' AND event_id IS NULL
                AND memory_id IN (SELECT value FROM json_each(?)) AND json_extract(payload_json,'$.state')='done'
                AND json_array_length(payload_json,'$.source.message_ids')>0 ORDER BY id DESC""", (_as_json(list(cards)),)):
            revisions.setdefault(('memory', mid), json.loads(raw))
    return revisions


# A merged story still cites its original stages. Only recovery also visits superseded copies.
CHAT_STAGES = """
    SELECT event_id,stage_id,at,payload_json FROM event_stages
    WHERE state='committed' AND json_valid(payload_json)
    UNION ALL
    SELECT e.event_id,s.stage_id,s.at,s.payload_json
    FROM events e JOIN json_each(e.payload_json,'$.story_coverage') old JOIN event_stages s ON s.stage_id=old.value
    WHERE ((e.status='merged' AND s.state='committed')
           OR (:recover AND s.state='superseded' AND e.event_id=s.event_id))
      AND json_valid(s.payload_json)
"""


def chat_drafts(db, message_ids):
    """One source lookup for a chat change and for recovery after an interrupted change."""
    rows = db.execute(f"""
        WITH drafts AS (
            SELECT event_id,stage_id,NULL AS memory_id,NULL AS seq,payload_json FROM ({CHAT_STAGES})
            UNION ALL
            SELECT r.event_id,NULL,r.memory_id,
                   CASE WHEN r.event_id IS NULL THEN r.id ELSE json_extract(r.payload_json,'$.revision_id') END,
                   r.payload_json FROM event_ledger r
            LEFT JOIN events e ON e.event_id=r.event_id
            WHERE r.kind='event-revision'
              AND (json_extract(r.payload_json,'$.state')='done' OR (:recover AND e.story_source='tidy'
                   AND json_extract(r.payload_json,'$.state')='superseded'
                   AND json_extract(r.payload_json,'$.revision_id')=json_extract(e.payload_json,'$.revision_id')))
        )
        SELECT d.event_id,d.stage_id,coalesce(d.memory_id,e.memory_id),d.seq,d.payload_json
        FROM drafts d LEFT JOIN events e ON e.event_id=d.event_id
        WHERE (json_extract(d.payload_json,'$.source_key') LIKE 'chat:%'
               OR json_extract(d.payload_json,'$.source.version') IS NOT NULL)
          AND (:recover OR EXISTS (SELECT 1 FROM json_each(d.payload_json,'$.source.message_ids')
                                    WHERE value IN (SELECT value FROM json_each(:ids))))
    """, {"recover": message_ids is None, "ids": _as_json(list(message_ids or ()))})
    for eid, sid, mid, seq, raw in rows:
        yield eid, sid, mid, seq, json.loads(raw or '{}') if message_ids is None else None


def legacy_panel_edits(db, event):
    """Older cards have a single edit flag. Only a changed story carries the event field."""
    fields = set()
    for raw, stamp in db.execute(
            "SELECT fields_json,time FROM versions WHERE memory_id=? AND operation_reason LIKE '% the memory page.'",
            (event['memory_id'],)):
        saved, edited = record_time(event.get('last_story_at')), record_time(stamp)
        if not saved or (edited and edited >= saved.replace(microsecond=0)):
            fields.update(json.loads(raw))
    return 'body' in fields or 'event:' + event['event_id'] in fields, 'title' in fields


def _undo_body_change(before, after, value, rolled_back, remaining):
    """Undo a local edit while preserving independent edits made afterwards."""
    if value == after:
        return before
    start = len(commonprefix((before, after)))
    end = len(commonprefix((before[start:][::-1], after[start:][::-1])))
    stop = len(after) - end
    if stop <= len(commonprefix((after, value))):
        pos = start
    elif len(after) - start <= len(commonprefix((after[::-1], value[::-1]))):
        pos = len(value) - (len(after) - start)
    elif start < stop and value.count(after[start:stop]) == 1:
        pos = value.index(after[start:stop])
    elif rolled_back:
        # A snapshot predating another withdrawal can contain invalid facts.
        return render_stages(remaining) if remaining is not None else value
    else:
        return before
    return value[:pos] + before[start:len(before) - end] + value[pos + stop - start:]


def undo_revisions(db, mid, revisions, *, remaining=None):
    """Walk the history once, newest first. Each snapshot predates its own change."""
    current = db.execute('SELECT body FROM memories WHERE id=?', (mid,)).fetchone()
    if not current or not revisions:
        return {}
    withdrawn = {r.get('version_seq') for r in revisions}
    retired = {seq for seq, in db.execute("""
        SELECT json_extract(payload_json,'$.version_seq') FROM event_ledger
        WHERE kind='event-revision' AND json_extract(payload_json,'$.state')='superseded'
          AND (memory_id=? OR event_id IN (SELECT event_id FROM events WHERE memory_id=?))""", (mid, mid))}
    changes = {}
    metadata = {'title', 'why_remembered'}
    after = current[0]
    manual = rolled_back = False
    for seq, fields, raw, reason in db.execute("""
            SELECT seq,fields_json,old_content,operation_reason FROM versions
            WHERE memory_id=? ORDER BY seq DESC""", (mid,)):
        fields = set(json.loads(fields))
        # A later valid title or reason replaces the entire field. Skip withdrawn predecessors.
        if reason != '原消息已变更':
            for field in metadata & fields:
                if seq not in retired:
                    metadata.remove(field)
                elif seq in withdrawn or field in changes:
                    changes[field] = parse_frontmatter(raw)[0].get(field) or ''
        if 'body' in fields:
            before = parse_frontmatter(raw)[1]
            if seq in withdrawn and not manual:
                changes['body'] = _undo_body_change(before, after, changes.get('body', current[0]), rolled_back, remaining)
            manual |= (reason or '').endswith(' the memory page.')
            rolled_back |= reason == '原消息已变更'
            after = before
        withdrawn.discard(seq)
        if not withdrawn and not metadata.intersection(changes):
            break
    return None if withdrawn else changes


def retire_chat_sources(db, event, removed, retired, preserved):
    """Invalidate cited writes. Only a recorded version can undo a rewrite."""
    eid, mid = event['event_id'], event['memory_id']
    scope = {'stage_ids': event.get('story_coverage', [])} if event.get('status') == 'merged' else {'event_id': eid}
    stages = read_rows(db, 'event-stages', stage_scope='committed', **scope)
    affected = [event_clock_time(s.get('saved_at')) for s in stages if s['stage_id'] in removed]
    remaining = ordered_stages(s for s in stages if s['stage_id'] not in removed)
    if removed:
        db.execute("UPDATE event_stages SET state='superseded' WHERE state='committed' "
                   "AND stage_id IN (SELECT value FROM json_each(?))", (_as_json(list(removed)),))

    changes = {}
    if retired:
        revisions = db.execute("""
            SELECT id,payload_json FROM event_ledger WHERE kind='event-revision' AND event_id=?
              AND json_extract(payload_json,'$.state')='done' ORDER BY id DESC""", (eid,)).fetchall()
        withdrawn, surviving = [], []
        for seq, raw in revisions:
            row = json.loads(raw)
            if row.get('revision_id') in retired:
                withdrawn.append(row)
                affected.append(event_clock_time(row.get('at')))
                db.execute("UPDATE event_ledger SET payload_json=json_set(payload_json,'$.state','superseded') WHERE id=?", (seq,))
            else:
                surviving.append(row.get('revision_id'))
        if event.get('revision_id') in retired:
            event['revision_id'] = next(iter(surviving), None)
        changes = undo_revisions(db, mid, withdrawn, remaining=remaining)
    if removed or changes is None:
        changes = changes or {}
        changes['body'] = preserved if preserved is not None else render_stages(remaining)

    since = min(affected).replace(microsecond=0) if affected and all(affected) else None
    hidden = set(event.get('withdrawn_versions', ()))
    for seq, stamp in db.execute("SELECT seq,time FROM versions WHERE memory_id=?", (mid,)):
        if not since or not (at := event_clock_time(stamp)) or at >= since:
            hidden.add(seq)
    event['withdrawn_versions'] = sorted(hidden)
    return remaining, stages[0]['stage_id'] if stages else None, changes


def imported_row_count(connection, source_file, sha256):
    row = connection.execute(
        "SELECT row_count FROM event_ledger_imports WHERE source_file=? AND sha256=? AND completed_at!=''",
        (source_file, sha256)).fetchone()
    return row[0] if row else None


def read_ledger(connection, kind, limit=None, *, event_id=None, stage_ids=None):
    stage_owner = kind == 'stage-evidence' and (event_id is not None or stage_ids is not None)
    terms, params = ([], []) if stage_owner else (['kind=?'], [kind])
    if event_id is not None:
        terms.append('event_id=?')
        params.append(event_id)
    if stage_ids is not None:
        if not stage_ids:
            return []
        terms.append('stage_id IN (SELECT value FROM json_each(?))')
        params.append(_as_json(stage_ids))
    payload = 'payload_json'
    if kind == 'stage-evidence':
        payload = ("json_set(payload_json,'$.event_id',event_id,'$.stage_id',stage_id)" if stage_owner else
                   "CASE WHEN stage_id IS NULL THEN payload_json ELSE json_insert(payload_json,'$.stage_id',stage_id) END")
    table = STAGE_EVIDENCE if stage_owner else 'event_ledger'
    sql = f'SELECT {payload} FROM {table} WHERE ' + ' AND '.join(terms)
    if limit is None:
        sql += ' ORDER BY ledger_seq,id'
    else:
        sql += ' ORDER BY ledger_seq DESC,id DESC LIMIT ?'
        params.append(int(limit))
    rows = [json.loads(row[0]) for row in connection.execute(sql, params)]
    return rows if limit is None else list(reversed(rows))


def write_state(connection, key, value):
    connection.execute(
        'INSERT INTO event_state(key,payload_json,updated_at) VALUES(?,?,?) '
        'ON CONFLICT(key) DO UPDATE SET payload_json=excluded.payload_json, '
        'updated_at=excluded.updated_at',
        (str(key), json.dumps(value, ensure_ascii=False, sort_keys=True), value.get('updated_at') if isinstance(value, dict) else None))


def read_state(connection, key):
    row = connection.execute('SELECT payload_json FROM event_state WHERE key=?', (str(key),)).fetchone()
    return json.loads(row[0]) if row is not None else {}


def use_current_body(event):
    """Only retire legacy story state once the replacement body has been written."""
    for key in ('story_pending', 'dirty', 'pending_review', 'story_coverage', 'story_through_id'):
        event.pop(key, None)
    event['story'] = None


def upsert_event(connection, row, *, commit=True, ensure=True):
    if ensure:
        ensure_schema(connection)
    event_id = str(row.get('event_id') or '').strip()
    if not event_id:
        return
    values = [(_as_json(row[key]) if key in _ARRAY_KEYS else row[key]) if key in row else None for key in _EVENT_KEYS]
    values[0] = event_id
    columns = ','.join((*EVENT_FIELDS, 'payload_json'))
    values.append(_as_json({k: v for k, v in row.items() if k not in _EVENT_KEYS and k != 'story_through'
                            and not (k == 'belief_history' and v is None)}))
    write = connection.execute(f"INSERT INTO events({columns}) VALUES({','.join('?' for _ in values)}) "
                       "ON CONFLICT(event_id) DO UPDATE SET "
                       + ','.join(f'{k}=excluded.{k}' for k in columns.split(',')[1:]), values)
    if commit:
        connection.commit()
    return write.rowcount == 1


def upsert_stage(connection, row, index=None, *, commit=True, ensure=True):
    if ensure:
        ensure_schema(connection)
    stage_id = str(row.get('stage_id') or '').strip()
    event_id = str(row.get('event_id') or '').strip()
    if not stage_id or not event_id:
        return
    link = row.get('related_memory_id') if row.get('state') == 'pending' else None
    keys = _STAGE_KEYS if link and connection.execute('SELECT 1 FROM memories WHERE id=? AND NOT is_deleted AND NOT is_tombstone', (link,)).fetchone() else (*_STAGE_KEYS, 'related_memory_id')
    write = connection.execute(
        'INSERT INTO event_stages(stage_id, event_id, at, state, text, facts_json, ord, payload_json) '
        'VALUES(?,?,?,?,?,?,COALESCE(?,(SELECT ord FROM event_stages WHERE stage_id=?), '
        '(SELECT COALESCE(MAX(ord),-1)+1 FROM event_stages)),?) '
        'ON CONFLICT(stage_id) DO UPDATE SET event_id=excluded.event_id, '
        'at=excluded.at, state=excluded.state, text=excluded.text, '
        'facts_json=excluded.facts_json, ord=excluded.ord, payload_json=excluded.payload_json',
        (stage_id, event_id, row.get('at'), row.get('state'), row.get('text'),
         _as_json(row.get('facts')), index, stage_id,
         _as_json({k: v for k, v in row.items() if k not in keys})))
    if commit:
        connection.commit()
    return write.rowcount == 1


def relocate_stages(connection, source, target, stage_ids=None):
    """Change ownership without reading or rewriting stage text, facts or order."""
    selected = "" if stage_ids is None else " AND stage_id IN (SELECT value FROM json_each(?))"
    args = (target, source)
    if stage_ids is not None:
        args += (_as_json(stage_ids),)
    return connection.execute(
        "UPDATE event_stages SET event_id=? "
        "WHERE event_id=? AND state='committed'" + selected, args).rowcount


_UNFINISHED_STAGES = "state IS NOT 'committed' AND state IS NOT 'superseded'"
_RUNNABLE_STAGES = f"""{_UNFINISHED_STAGES} AND NOT EXISTS (
    SELECT 1 FROM memories m WHERE m.bucket='archive' AND m.id=COALESCE(
        (SELECT NULLIF(e.memory_id,'') FROM events e WHERE e.event_id=event_stages.event_id),
        json_extract(event_stages.payload_json,'$.event_row.memory_id'))
)"""


def has_unfinished_stages(db, event_ids):
    return db.execute(f"SELECT 1 FROM event_stages WHERE {_UNFINISHED_STAGES} "
                      "AND event_id IN (SELECT value FROM json_each(?)) LIMIT 1", (_as_json(list(event_ids)),)).fetchone() is not None


def _duplicate_memories(status):
    return ("SELECT memory_id FROM events WHERE memory_id IS NOT NULL AND "
            + current_event_sql(status) + " GROUP BY memory_id HAVING COUNT(*) > 1")


def uncovered_stages_map(connection, pending):
    """Read only the requested legacy events still missing a part of their story."""
    if not pending:
        return {}
    grouped = {eid: [] for eid in pending}
    for row in read_rows(connection, 'event-stages', stage_scope='committed', event_ids=list(pending)):
        eid = row.get('event_id')
        if eid in pending and row.get('stage_id') not in pending[eid]:
            grouped[eid].append(row)
    return {eid: ordered_stages(rows) for eid, rows in grouped.items() if rows}


def read_rows(connection, table, event_id=None, *, record_stage=None, stage_ids=None, memory_id=None,
              stage_scope=None, event_scope=None, event_ids=None):
    """Read canonical rows, loading only the requested event or stages and their extensions."""
    terms, args = (['event_id=?'], (event_id,)) if event_id is not None else ([], ())
    headers, export = event_scope == 'headers', event_scope == 'export'
    if table == 'events':
        active = current_event_sql()
        if memory_id is not None:
            terms, args = ['memory_id=?', active], (memory_id,)
        elif event_ids is not None:
            terms, args = ['event_id IN (SELECT value FROM json_each(?))'], (_as_json(event_ids),)
        elif event_scope == 'duplicates':
            terms, args = [active, f"memory_id IN ({_duplicate_memories('status')})"], ()
        keys, required, order = _EVENT_KEYS, ('first_at', 'last_at'), 'event_id'
        fields = ('NULL' if headers and col == 'story' else col for col in EVENT_FIELDS)
    elif table == 'event-stages':
        table, keys, order = 'event_stages', _STAGE_KEYS, 'ord,stage_id'
        fields = ("NULLIF(facts_json,'')" if col == 'facts_json' else col for col in STAGE_FIELDS)
        required, headers, export = keys, False, False
        if stage_scope in ('committed', 'unfinished'):
            terms.append("state='committed'" if stage_scope == 'committed' else _UNFINISHED_STAGES)
        elif stage_scope == 'runnable':
            terms.append(_RUNNABLE_STAGES)
        if event_ids is not None:
            terms.append("event_id IN (SELECT value FROM json_each(?))")
            args += (_as_json(event_ids),)
        if stage_ids is not None:
            terms.append("stage_id IN (SELECT value FROM json_each(?))")
            args += (_as_json(stage_ids),)
        if record_stage is not None:
            stage_id, key = record_stage
            terms, args = ['stage_id=?'], (stage_id,)
            if key:
                terms[0] += " OR (state IN ('pending','committed') AND json_extract(payload_json,'$.source_key')=?)"
                args += (key,)
    else:
        return []
    if export:
        fields = (*fields, '(SELECT COUNT(*) FROM event_sources WHERE event_sources.event_id=events.event_id)')
    where = ' WHERE ' + ' AND '.join(terms) if terms else ''
    rows = []
    for *values, raw in connection.execute(f"SELECT {','.join(fields)},payload_json FROM {table}{where} ORDER BY {order}", args):
        item = _native_row(keys, values, json.loads(raw or '{}'), required=required)
        if headers:
            item.pop('story', None)
        rows.append({**{key: item.get(key) for key in keys}, 'source_count': values[-1],
                     'payload': item if raw is not None else None} if export else item)
    return rows


def retire_pending(connection, stage_ids):
    # A pending stage was never part of a saved story.
    connection.execute(
        "UPDATE event_stages SET state='superseded', "
        "payload_json=json_set(json_remove(payload_json, '$.event_row', '$.state', '$.related_memory_id'), "
        "'$.superseded_at',json_extract(payload_json,'$.saved_at')) "
        "WHERE stage_id IN (SELECT value FROM json_each(?)) AND " + _UNFINISHED_STAGES,
        (_as_json(list(stage_ids)),))


def event_snapshot(connection, event_id):
    event = next(iter(read_rows(connection, 'events', event_id)), None)
    stages = read_rows(connection, 'event-stages', event_id, stage_scope='committed')
    return event, ordered_stages(stages)


def read_event(connection, event_id):
    """Read the full story and its ordered stages."""
    item = next(iter(read_rows(connection, 'events', event_id, event_scope='export')), None)
    if item is None:
        return None
    item['stages'] = read_rows(connection, 'event-stages', event_id)
    return item


def ordered_stages(rows):
    def instant(row):
        stamp = record_time(row.get('at')) or record_time(row.get('saved_at'))
        return stamp.astimezone().timestamp() if stamp else float('-inf')

    return sorted(rows, key=instant)


def stage_summary(stages):
    ordered = ordered_stages(stages)
    known = [stage['at'] for stage in ordered if stage.get('at_known', True) and record_time(stage.get('at'))]
    return {'stage_count': len(ordered), 'belief_history': None,
            'first_at': known[0] if known else None, 'last_at': known[-1] if known else None,
            'first_at_known': bool(known), 'last_at_known': bool(known)}


def belief_history(stages):
    history = []
    for stage in stages:
        belief = stage.get('interpretation')
        if not belief:
            continue
        if history and history[-1]['belief'] != belief:
            history[-1]['invalid_at'] = stage.get('at') or stage.get('saved_at')
        history.append({'at': stage.get('at'), 'valid_from': stage.get('at') or stage.get('saved_at'),
                        'invalid_at': None, 'belief': belief, 'stage_id': stage.get('stage_id')})
    return history


def recorded_revision(connection, source_key, *, memory_id=None, event_id=None):
    if not source_key:
        return None
    return connection.execute(f"""
        SELECT m.id, e.event_id FROM event_ledger r
        LEFT JOIN events e ON e.event_id=r.event_id
        JOIN memories m ON m.id=COALESCE(e.memory_id,r.memory_id)
        WHERE r.kind='event-revision' AND json_extract(r.payload_json,'$.state')='done'
          AND json_extract(r.payload_json,'$.source_key')=:source AND {ACTIVE_MEMORY_SQL}
          AND (:event IS NULL OR e.event_id=:event) AND (:mid IS NULL OR m.id=:mid)
        ORDER BY r.id DESC LIMIT 1
    """, dict(source=source_key, event=event_id, mid=memory_id)).fetchone()


def has_pending_recovery(connection):
    return connection.execute(f"SELECT 1 FROM event_stages WHERE {_RUNNABLE_STAGES} LIMIT 1").fetchone() is not None or (
        connection.execute(_duplicate_memories('status')).fetchone() is not None)
