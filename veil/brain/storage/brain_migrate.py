"""Upgrade Brain and profile SQLite storage."""
from __future__ import annotations

import base64
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from veil.brain.storage import brain_events, brain_writer
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.primitives import LOOKUP_TYPES, parse_frontmatter, sha256_hex


@contextmanager
def profile_revisions(path, legacy_body, versions, journal, *, writing=False):
    path = Path(path)
    created = not path.exists() or path.stat().st_size == 0
    committed = False
    db = sqlite3.connect(path, timeout=30)
    try:
        with db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if writing or version == 0:
                db.execute('BEGIN IMMEDIATE')
                version = db.execute('PRAGMA user_version').fetchone()[0]
                if version == 0:
                    db.execute("CREATE TABLE revisions (seq INTEGER PRIMARY KEY, body TEXT, change TEXT)")
                    raw, history = _legacy_profile_snapshot(legacy_body, versions, journal)
                    db.executemany('INSERT INTO revisions(change) VALUES(?)', ((line,) for line in history))
                    if raw is not None:
                        db.execute('INSERT INTO revisions(body) VALUES(?)', (raw,))
                    db.execute('PRAGMA user_version=1')
            if version not in (0, 1):
                raise ValueError('Unsupported profile database version')
            yield db
        committed = db.execute('PRAGMA user_version').fetchone()[0] != 0
    finally:
        db.close()
        if created and not committed:
            path.unlink(missing_ok=True)


def append_profile_revision(db: sqlite3.Connection, body: str, change: str) -> None:
    db.execute('INSERT INTO revisions(body, change) VALUES(?,?)', (body, change))


def _legacy_profile_snapshot(legacy_body, versions, journal):
    # Interpret the last published legacy transaction without mutating old backup files.
    def read(path):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    record = read(journal)
    raw, history = read(legacy_body), read(versions)
    if record is not None:
        pending = json.loads(record)
        if pending['state'] == 'prepared':
            raw = pending['body']
            raw = base64.b64decode(raw, validate=True) if raw is not None else None
            length = pending['versions_size']
            if length is None:
                history = None
            elif type(length) is not int or not 0 <= length <= len(history or b''):
                raise ValueError('Incomplete legacy profile history')
            else:
                history = (history or b'')[:length]
        elif pending['state'] != 'committed':
            raise ValueError('Invalid legacy profile transaction')
    rows = []
    for line in (history or b'').decode('utf-8', errors='replace').splitlines():
        try:
            if isinstance(json.loads(line), dict):
                rows.append(line)
        except ValueError:
            continue
    return raw.decode('utf-8') if raw is not None else None, rows


def _compact_event_extensions(db):
    """Promote legacy values before retiring their proven duplicate copies."""
    key = brain_events.NATIVE_EVENT_FIELDS_KEY
    if db.execute('SELECT 1 FROM meta WHERE key=?', (key,)).fetchone():
        return
    verified = False
    for table, names in (('events', brain_events.EVENT_FIELDS), ('event_stages', brain_events.STAGE_FIELDS)):
        primary = names[0]
        available = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
        columns = [name for name in names if name in available]
        if not columns or 'payload_json' not in available:
            continue
        # Stage ownership, state, and detached event links are *always* native.
        promotable = columns[2:] if table == 'events' else ()
        fields = ','.join((*columns, *(f'CASE WHEN {c} IS NULL THEN {brain_events.legacy_event_value(c)} END'
                                       for c in promotable)))
        for row_id, raw, *values in db.execute(f"SELECT {primary},payload_json,{fields} FROM {table} "
                                               "WHERE json_valid(payload_json)"):
            ext = json.loads(raw)
            if not isinstance(ext, dict):
                continue
            original = dict(zip(columns, values))
            changes = {c: x for c, x in zip(promotable, values[len(columns):]) if original[c] is None and x is not None}
            count = len(ext)
            for column, val in (original | changes).items():
                field = column.removesuffix('_json')
                if field in ext and val is not None:
                    native = json.loads(val) if column.endswith('_json') else val
                    if ext[field] == native:
                        del ext[field]
            if changes or len(ext) != count:
                if not verified:
                    brain_writer.verify_trusted_digest(db)
                    verified = True
                changes['payload_json'] = json.dumps(ext, ensure_ascii=False, sort_keys=True)
                assignments = ','.join(f'{c}=?' for c in changes)
                db.execute(f'UPDATE {table} SET {assignments} WHERE {primary}=?', (*changes.values(), row_id))
    if verified:
        brain_writer.apply_digest(db)
    db.execute('INSERT INTO meta(key,value) VALUES(?,?)', (key, '1'))

def _repair_legacy_visibility(db):
    # Retire only the old quiet switch. Bucket/type and explicit non-library provenance are not that switch.
    active = """NOT is_tombstone AND NOT is_deleted AND (is_hidden=1 OR dont_surface=1)
        AND ((bucket IN ('dynamic','permanent') AND coalesce(nullif(type,''),bucket) IN (SELECT value FROM json_each(?)))
             OR (bucket='archive' AND type='archived'))
        AND json_valid(frontmatter_json) AND coalesce(source_tool,'')!='letter'
        AND coalesce(json_extract(frontmatter_json,'$.source_tool'),'')!='letter'
        AND coalesce(json_extract(frontmatter_json,'$.original_type'),'') NOT IN ('self','i','letter','plan','unknown')
        AND NOT EXISTS (SELECT 1 FROM json_each(frontmatter_json,'$.tags') WHERE value='__letter__')
        AND (tags_json IS NULL OR (json_valid(tags_json) AND NOT EXISTS (
            SELECT 1 FROM json_each(CASE WHEN json_valid(tags_json) THEN tags_json END) WHERE value='__letter__')))"""
    active += " AND NOT EXISTS (SELECT 1 FROM delete_requests d WHERE d.memory_id=memories.id AND d.status='pending')"
    args = (json.dumps(LOOKUP_TYPES),)
    # Older panel archives emitted a spurious lan_edit. Keep the mark if any edit is unaccounted for.
    archive_only = db.execute("""
        SELECT s.memory_id FROM sidecar_state s JOIN sidecar_events e ON e.memory_id=s.memory_id
        LEFT JOIN sidecar_events a ON a.seq=e.seq-1 AND a.memory_id=e.memory_id AND a.kind='archived'
            AND substr(a.time,1,19)=substr(e.time,1,19)
            AND NOT EXISTS (SELECT 1 FROM versions v WHERE v.memory_id=e.memory_id
                            AND substr(v.time,1,19)=substr(e.time,1,19))
        WHERE s.lan_edited IS NOT NULL AND e.kind='lan_edit'
        GROUP BY s.memory_id HAVING count(*)=count(a.seq) AND max(e.time)=s.lan_edited
    """).fetchall()
    if archive_only or db.execute(f'SELECT 1 FROM memories WHERE {active} LIMIT 1', args).fetchone():
        brain_writer.verify_trusted_digest(db)
        db.executemany('UPDATE sidecar_state SET lan_edited=NULL WHERE memory_id=?', archive_only)
        db.execute(f'UPDATE memories SET is_hidden=0,dont_surface=0 WHERE {active}', args)
        brain_writer.apply_digest(db)


def reconcile_sidecar_state(connection):
    """Repair old unlink and merge rows once before readers stop folding the audit log."""
    key = 'p7_sidecar_state_v1'
    if connection.execute('SELECT 1 FROM meta WHERE key=?', (key,)).fetchone():
        return
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        relations = {}
        merges = {}
        query = """SELECT memory_id,kind,to_id,raw_json FROM sidecar_events
                   WHERE kind IN ('link','unlink','merged','merged_into','unarchived')
                   ORDER BY seq"""
        for memory_id, kind, target, payload in connection.execute(query):
            try:
                raw = json.loads(payload or '{}')
            except ValueError:
                raw = {}
            if not isinstance(raw, dict):
                raw = {}
            target = target or raw.get('to') or raw.get('merged_into')
            if kind in ('link', 'unlink') and isinstance(target, str):
                relations[memory_id, target] = kind
            elif kind in ('merged', 'merged_into', 'unarchived'):
                merges[memory_id] = target if kind != 'unarchived' else None
        states = {row[0]: (row[1], row[2]) for row in connection.execute(
            'SELECT memory_id,links_json,merged_into FROM sidecar_state')}
        removals = []
        for memory_id in {mid for (mid, _), kind in relations.items() if kind == 'unlink'}:
            raw = json.loads(states.get(memory_id, ('[]', None))[0] or '[]')
            if isinstance(raw, list):
                links = [key for key in raw if not isinstance(key, str) or relations.get((memory_id, key)) != 'unlink']
                if links != raw:
                    removals.append((json.dumps(links, ensure_ascii=False), memory_id))
        repairs = [(mid, target) for mid, target in merges.items()
                   if isinstance(target, str) and states.get(mid, ('[]', None))[1] is None]
        if removals or repairs:
            brain_writer.verify_trusted_digest(connection)
            connection.executemany('UPDATE sidecar_state SET links_json=? WHERE memory_id=?', removals)
            for memory_id, target in repairs:
                connection.execute(
                    "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,merged_into) "
                    "VALUES(?,0,'[]','[]',?) ON CONFLICT(memory_id) DO UPDATE SET "
                    "merged_into=excluded.merged_into",
                    (memory_id, target))
            brain_writer.apply_digest(connection)
        connection.execute('INSERT INTO meta(key,value) VALUES(?,?)', (key, '1'))


def index_library_text(db):
    # Contentless trigram indexes are rebuilt from the current authority once, and maintained by SQLite.
    previous = db.execute("SELECT sql FROM sqlite_schema WHERE name='library_event_stages_insert'").fetchone()
    if previous and 'char(1)' in previous[0]:
        return
    fields = (
        ('memories', ('title','name','id','why_remembered','body'),
         "coalesce(nullif({p}title,''),nullif({p}name,''),{p}id)||' '||coalesce({p}why_remembered,'')"
         "||' '||coalesce({p}body,'')||' '||{p}id"),
        ('events', ('story',), '{p}story'),
        # Mask escaped backslashes with a control byte that cannot occur literally in JSON.
        # Then replace true NUL escapes before the older JSON decoder gets the value.
        ('event_stages', ('payload_json',), "CASE WHEN json_valid({p}payload_json) THEN json_extract("
         "replace(replace(replace({p}payload_json -> '$.why',char(92)||char(92),char(1)),"
         "char(92)||'u0000',' '),char(1),char(92)||char(92)),'$') END"),
    )
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='library_memories'").fetchone():
        db.execute('PRAGMA secure_delete=ON')
        for table, _, _ in fields:
            index = 'library_' + table
            for change in ('insert', 'delete', 'update'):
                db.execute(f'DROP TRIGGER IF EXISTS {index}_{change}')
            db.execute(f'DROP TABLE IF EXISTS {index}')
    for table, columns, text in fields:
        index = 'library_' + table
        # Older trigram tokenizers stop at NUL. JSON quoting keeps the same ASCII/CJK
        # anchor characters intact; the final match still checks the unmodified text.
        text = f"nullif(json_quote({text}),'null')"
        try:
            db.execute(f"CREATE VIRTUAL TABLE {index} USING fts5(text,content='',tokenize='trigram',detail=none,columnsize=0)")
        except sqlite3.OperationalError as exc:
            if table == 'memories' and str(exc) in ('no such module: fts5','no such tokenizer: trigram'):
                return
            raise
        db.execute(f'INSERT INTO {index}(rowid,text) SELECT rowid,{text.format(p="")} FROM {table}')
        insert = f'INSERT INTO {index}(rowid,text) VALUES(new.rowid,{text.format(p="new.")});'
        remove = f"INSERT INTO {index}({index},rowid,text) VALUES('delete',old.rowid,{text.format(p='old.')});"
        changed = ' OR '.join(f'new.{column} IS NOT old.{column}' for column in columns)
        for change, sql, when in (('insert',insert,''), ('delete',remove,''),
                                  ('update of ' + ','.join(columns),remove+insert,' WHEN '+changed)):
            db.execute(f'CREATE TRIGGER {index}_{change.split()[0]} AFTER {change} ON {table}{when} BEGIN {sql} END')


def compact_cards(connection):
    key = 'raw_card_prefix_v1'
    if connection.execute('SELECT 1 FROM meta WHERE key=?', (key,)).fetchone():
        return
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        compact = [(prefix, memory_id) for memory_id, raw, body in connection.execute(
            "SELECT id,raw_markdown,body FROM memories WHERE typeof(raw_markdown)='text'")
            if isinstance(prefix := brain_writer.card_storage(raw, body), bytes)]
        if compact:
            brain_writer.verify_trusted_digest(connection)
            connection.executemany('UPDATE memories SET raw_markdown=? WHERE id=?', compact)
            brain_writer.apply_digest(connection)
        connection.execute('INSERT INTO meta(key,value) VALUES(?,?)', (key, '1'))


def _promote_event_history(db):
    """Match an old timeline original to its exact card history once, not whenever Lan opens it."""
    marker = 'event_history_v1'
    if db.execute('SELECT 1 FROM meta WHERE key=?', (marker,)).fetchone():
        return

    rows = db.execute("""SELECT l.id,l.event_id,l.source_file,l.payload_json,v.seq,v.fields_json,v.old_content
        FROM event_ledger l JOIN versions v ON v.memory_id=l.memory_id AND v.time=l.at
        WHERE l.kind='event-version' AND l.event_id IS NOT NULL""")
    matches = {}
    for lid, event_id, source, payload, seq, fields, archived in rows:
        full = json.loads(payload).get('old_story')
        if not archived or not isinstance(full, str) or not full.strip():
            continue
        body = parse_frontmatter(archived)[1].strip()
        flat = ' '.join(full.split())
        left, gap, right = body.partition(' … ')
        if ' '.join(body.split()) == flat or (gap and left and right and len(body) < len(flat)
                and flat.startswith(left) and flat.endswith(right)):
            matches.setdefault(seq, []).append((lid, event_id, source, fields, archived, full))
    from collections import Counter
    receipts = Counter(value[0] for values in matches.values() for value in values)
    changes = [(seq, *values[0]) for seq, values in matches.items()
               if len(values) == 1 and receipts[values[0][0]] == 1]
    if changes:
        brain_writer.verify_trusted_digest(db)
    for seq, lid, event_id, source, fields, archived, full in changes:
        archived = brain_writer._with_metadata(archived, {}, body=full)
        fields = sorted(set(json.loads(fields) + ['story', f'event:{event_id}']))
        db.execute('UPDATE versions SET fields_json=?,old_content=?,old_sha256=? WHERE seq=?',
                   (json.dumps(fields), archived, sha256_hex(archived), seq))
        if source == '__live__':
            db.execute('DELETE FROM event_ledger WHERE id=?', (lid,))
    if changes:
        brain_writer.apply_digest(db)
    db.execute('INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)', (marker, '1'))


def migrate_role(store, role):
    db_path = Path(store.root) / role / 'brain.db'
    if not db_path.is_file():
        return
    with write_lock(store, role), closing(sqlite3.connect(db_path, timeout=30)) as db:
        brain_writer.ensure_schema(db)
        reconcile_sidecar_state(db)
        compact_cards(db)
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("CREATE INDEX IF NOT EXISTS versions_memory_time ON versions(memory_id,time)")
            db.execute("CREATE INDEX IF NOT EXISTS pending_deletes ON delete_requests(memory_id) WHERE status='pending'")
            db.execute("CREATE INDEX IF NOT EXISTS events_memory ON events(memory_id)")
            db.execute("CREATE INDEX IF NOT EXISTS stages_owner ON event_stages(event_id)")
            db.execute("DROP INDEX IF EXISTS versions_memory")  # the covering index has the same leftmost key
            _repair_legacy_visibility(db)
            if brain_writer.migrate_continuations(db):
                brain_writer.apply_digest(db)
            event_tables = {'event_ledger', 'event_state'}
            if (any(not columns.keys() <= brain_events._columns(db, table) for table, columns in
                    (('events', brain_events.EVENT_COLUMNS), ('event_stages', brain_events.STAGE_COLUMNS)))
                    or not event_tables <= {row[0] for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}):
                brain_writer.verify_trusted_digest(db)
                brain_events.ensure_schema(db, commit=False)
                brain_writer.apply_digest(db)
            _compact_event_extensions(db)
            _promote_event_history(db)
            index_library_text(db)
