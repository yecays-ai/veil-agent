"""Ticket P2-A: full event-story storage in Brain.

The P0-A schema only kept the event -> memory mapping. This module extends it to hold the story,
stages, sources and provenance for every event, losslessly. It is additive and idempotent.
"""
from __future__ import annotations

import json
import sqlite3

SCHEMA_VERSION = 5

# P3-2: every remaining event-lifecycle ledger is a virtual JSONL path backed by brain.db.
# Rows keep their source line position; identical legal rows are never collapsed.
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


def _columns(connection, table):
    return {row[1] for row in connection.execute('PRAGMA table_info(%s)' % table)}


def ensure_schema(connection):
    """Add the P2-A columns once; safe to run on every open."""
    for table, columns in (('events', EVENT_COLUMNS), ('event_stages', STAGE_COLUMNS)):
        existing = _columns(connection, table)
        for name, kind in columns.items():
            if name not in existing:
                connection.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, name, kind))
    connection.executescript(EVENT_LEDGER_SCHEMA)
    connection.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                       (str(SCHEMA_VERSION),))
    connection.commit()


def _as_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True) if value is not None else None


def append_ledger(connection, kind, row, *, source_file='__live__', source_seq=None,
                  ledger_seq=None):
    """Append one lossless row. Legacy migration supplies source_seq so duplicate rows and
    original order are preserved; live appends get the next per-ledger position. Callers must
    have initialized the schema; this function deliberately never commits a caller's transaction."""
    payload = json.dumps(dict(row), ensure_ascii=False, sort_keys=True)
    if ledger_seq is None:
        top = connection.execute(
            'SELECT COALESCE(MAX(ledger_seq), -1) + 1 FROM event_ledger').fetchone()
        ledger_seq = int(top[0] if top else 0)
    connection.execute(
        'INSERT INTO event_ledger(ledger_seq,kind,source_file,source_seq,at,event_id,'
        'stage_id,memory_id,payload_json) VALUES(?,?,?,?,?,?,?,?,?)',
        (int(ledger_seq), kind, source_file, source_seq,
         row.get('at') or row.get('time'), row.get('event_id'), row.get('stage_id'),
         row.get('memory_id'), payload))
    return payload


def ledger_imported(connection, source_file, sha256=None):
    try:
        row = connection.execute(
            'SELECT sha256,row_count,completed_at FROM event_ledger_imports WHERE source_file=?',
            (source_file,)).fetchone()
    except sqlite3.Error:
        return False
    if row is None or not row[2]:
        return False
    return sha256 is None or row[0] == sha256


def read_ledger(connection, kind, limit=None, *, event_id=None, stage_ids=None):
    terms, params = ['kind=?'], [kind]
    if event_id is not None:
        terms.append('event_id=?')
        params.append(event_id)
    if stage_ids is not None:
        if not stage_ids:
            return []
        terms.append('stage_id IN (%s)' % ','.join('?' for _ in stage_ids))
        params.extend(stage_ids)
    sql = 'SELECT payload_json FROM event_ledger WHERE ' + ' AND '.join(terms)
    if limit is None:
        sql += ' ORDER BY ledger_seq,id'
    else:
        sql += ' ORDER BY ledger_seq DESC,id DESC LIMIT ?'
        params.append(int(limit))
    rows = [json.loads(row[0]) for row in connection.execute(sql, params)]
    return rows if limit is None else list(reversed(rows))


def write_state(connection, key, value, *, commit=True):
    connection.execute(
        'INSERT INTO event_state(key,payload_json,updated_at) VALUES(?,?,?) '
        'ON CONFLICT(key) DO UPDATE SET payload_json=excluded.payload_json, '
        'updated_at=excluded.updated_at',
        (str(key), json.dumps(value, ensure_ascii=False, sort_keys=True), value.get('updated_at') if isinstance(value, dict) else None))
    if commit:
        connection.commit()


def read_state(connection, key):
    try:
        row = connection.execute('SELECT payload_json FROM event_state WHERE key=?', (str(key),)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    try:
        return json.loads(row[0])
    except ValueError:
        return None


def upsert_event(connection, row, *, commit=True, ensure=True):
    if ensure:
        ensure_schema(connection)
    event_id = str(row.get('event_id') or '').strip()
    if not event_id:
        return
    sources = row.get('sources') or []
    connection.execute(
        'INSERT INTO events(event_id, memory_id, source_count) VALUES(?,?,?) '
        'ON CONFLICT(event_id) DO UPDATE SET memory_id=excluded.memory_id, '
        'source_count=excluded.source_count',
        (event_id, row.get('memory_id'), len(sources) if isinstance(sources, list) else 0))
    connection.execute(
        'UPDATE events SET story=?, title=?, status=?, first_at=?, last_at=?, story_source=?, '
        'confidence=?, approved=?, created_at=?, updated_at=?, related_events_json=?, '
        'previous_events_json=?, source_parts_json=?, sources_json=?, payload_json=?, '
        'import_baseline=?, import_signature=? WHERE event_id=?',
        (row.get('story'), row.get('title'), row.get('status'), row.get('first_at'),
         row.get('last_at'), row.get('story_source'), row.get('confidence'),
         int(bool(row.get('approved'))), row.get('created_at'), row.get('updated_at'),
         _as_json(row.get('related_events')), _as_json(row.get('previous_events')),
         _as_json(row.get('source_parts')), _as_json(sources), _as_json(row),
         int(bool(row.get('import_baseline'))), row.get('import_signature'), event_id))
    if commit:
        connection.commit()


def upsert_stage(connection, row, index=None, *, commit=True, ensure=True):
    if ensure:
        ensure_schema(connection)
    stage_id = str(row.get('stage_id') or '').strip()
    event_id = str(row.get('event_id') or '').strip()
    if not stage_id or not event_id:
        return
    if index is None:
        existing = connection.execute(
            'SELECT ord FROM event_stages WHERE stage_id=?', (stage_id,)).fetchone()
        if existing is not None:
            index = existing[0]
        else:
            top = connection.execute(
                'SELECT COALESCE(MAX(ord), -1) + 1 FROM event_stages').fetchone()
            index = int(top[0] if top else 0)
    connection.execute(
        'INSERT INTO event_stages(stage_id, event_id, at, state, text, facts_json, ord, payload_json) '
        'VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(stage_id) DO UPDATE SET event_id=excluded.event_id, '
        'at=excluded.at, state=excluded.state, text=excluded.text, '
        'facts_json=excluded.facts_json, ord=excluded.ord, payload_json=excluded.payload_json',
        (stage_id, event_id, row.get('at'), row.get('state'), row.get('text'),
         _as_json(row.get('facts')), index, _as_json(dict(row))))
    if commit:
        connection.commit()


def read_rows(connection, table, event_id=None, *, record_stage=None, memory_id=None):
    """JSONL-shaped rows, merging the lossless payload with the extracted columns."""
    rows = []
    where = ' WHERE event_id=?' if event_id is not None else ''
    args = (event_id,) if event_id is not None else ()
    if table == 'events':
        if memory_id is not None:
            where = " WHERE memory_id=? AND status IS NOT 'merged'"
            args = (memory_id,)
        for item in connection.execute('SELECT payload_json FROM events' + where + ' ORDER BY event_id', args):
            payload = json.loads(item[0]) if item[0] else {}
            rows.append(payload)
    elif table == 'event-stages':
        if record_stage is not None:
            stage_id, source_key = record_stage
            where = ' WHERE stage_id=?'
            args = (stage_id,)
            if source_key:
                where += " OR (state IN ('pending', 'committed') AND json_extract(payload_json, '$.source_key')=?)"
                args += (source_key,)
        for item in connection.execute('SELECT text, facts_json, at, state, stage_id, event_id, '
                                       'payload_json FROM event_stages' + where + ' ORDER BY ord, stage_id', args):
            payload = json.loads(item[6]) if item[6] else {}
            payload.update({'stage_id': item[4], 'event_id': item[5], 'at': item[2],
                            'state': item[3], 'text': item[0],
                            'facts': json.loads(item[1]) if item[1] else None})
            rows.append(payload)
    return rows


def journal_stage(connection, stage, event, *, supersede):
    # The replacement and retirement of older retries are one recoverable journal write.
    upsert_stage(connection, {**stage, 'state': 'pending', 'event_row': event}, commit=False, ensure=False)
    if supersede:
        rows = read_rows(connection, 'event-stages', record_stage=(stage['stage_id'], stage['source_key']))
        for row in rows:
            if row['state'] == 'pending' and row['stage_id'] != stage['stage_id']:
                row.pop('event_row', None)
                upsert_stage(connection, {**row, 'state': 'superseded'}, commit=False, ensure=False)


def read_event(connection, event_id):
    """Full story plus stages, used by the export and by P2-B's read adapter."""
    row = connection.execute(
        'SELECT event_id, memory_id, source_count, story, title, status, first_at, last_at, '
        'story_source, confidence, approved, created_at, updated_at, related_events_json, '
        'previous_events_json, source_parts_json, sources_json, payload_json '
        'FROM events WHERE event_id=?', (event_id,)).fetchone()
    if row is None:
        return None
    keys = ('event_id', 'memory_id', 'source_count', 'story', 'title', 'status', 'first_at',
            'last_at', 'story_source', 'confidence', 'approved', 'created_at', 'updated_at',
            'related_events', 'previous_events', 'source_parts', 'sources', 'payload')
    item = dict(zip(keys, row))
    for key in ('related_events', 'previous_events', 'source_parts', 'sources', 'payload'):
        item[key] = json.loads(item[key]) if isinstance(item[key], str) else item[key]
    item['stages'] = []
    for stage in connection.execute(
            'SELECT stage_id, event_id, at, state, text, facts_json, payload_json '
            'FROM event_stages WHERE event_id=? ORDER BY ord, stage_id', (event_id,)):
        payload = json.loads(stage[6]) if stage[6] else {}
        payload.update({'stage_id': stage[0], 'event_id': stage[1], 'at': stage[2],
                        'state': stage[3], 'text': stage[4],
                        'facts': json.loads(stage[5]) if stage[5] else None})
        item['stages'].append(payload)
    return item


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


def has_pending_recovery(pending_stages, events, revisions, *, check_duplicates=False):
    if pending_stages or any(e.get('dirty') for e in events.values()):
        return True
    try:
        rows = [r for r in revisions() if isinstance(r, dict)]
    except Exception:
        rows = []
    done = {r.get('revision_id') for r in rows if r.get('state') in ('done', 'superseded')}
    if any(r.get('state') == 'begin' and r.get('revision_id') not in done for r in rows):
        return True
    mids = [e.get('memory_id') for e in events.values()
            if e.get('status') != 'merged' and isinstance(e.get('memory_id'), str)]
    return check_duplicates and len(mids) != len(set(mids))
