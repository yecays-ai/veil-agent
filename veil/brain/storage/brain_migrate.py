"""Commit and verify event ledgers before archiving their original bytes."""
from __future__ import annotations

import base64
import logging
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from veil.brain.storage import brain_events
from veil.brain.storage import brain_writer
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.primitives import (
    FAILURE_LEDGER, LOOKUP_TYPES, REVIEW_ARCHIVE_PREFIX, REVIEW_LEDGER,
    legacy_failure_ref, parse_frontmatter, record_time, sha256_hex,
)
from veil.core.agent_types import UserError
from veil.paths import atomic_write_bytes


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


def _archive_dir(role_dir):
    return role_dir / 'archive' / ('pre-p3-2-event-ledgers-' + time.strftime('%Y%m%dT%H%M%S'))


def _read_records(raw, name, *, state=False):
    try:
        text = raw.decode('utf-8')
        records = [json.loads(text)] if state else [json.loads(line) for line in text.split('\n') if line.strip()]
    except ValueError as exc:
        raise RuntimeError(f'无法解析事件账本 {name}：{exc}') from exc
    if any(not isinstance(row, dict) for row in records):
        raise RuntimeError(f'事件账本 {name} 含有非对象行')
    return records


def _import_file(db, name, kind, raw, imported_at):
    digest = sha256_hex(raw)
    seen = brain_events.imported_row_count(db, name, digest)
    if seen is not None:
        return {'rows': seen, 'sha256': digest, 'kind': kind}

    rows = _read_records(raw, name, state=kind == 'event-state')
    if kind == 'event-state':
        brain_events.write_state(db, 'event-dream', rows[0])
    elif kind in ('events', 'event-stages'):
        for index, row in enumerate(rows):
            if kind == 'events':
                wrote = brain_events.upsert_event(db, row, commit=False, ensure=False)
            else:
                wrote = brain_events.upsert_stage(db, row, index, commit=False, ensure=False)
            if row.get('event_id' if kind == 'events' else 'stage_id') and not wrote:
                raise RuntimeError(f'{name} 第 {index + 1} 行未写入 Brain')
    else:
        db.execute('DELETE FROM event_ledger WHERE source_file=?', (name,))
        for index, row in enumerate(rows):
            brain_events.append_ledger(db, kind, row, source_file=name, source_seq=index, ledger_seq=index)
        if db.execute('SELECT COUNT(*) FROM event_ledger WHERE source_file=?', (name,)).fetchone()[0] != len(rows):
            raise RuntimeError(f'事件账本 {name} 行数校验失败')
    db.execute('INSERT OR REPLACE INTO event_ledger_imports(source_file,sha256,row_count,completed_at) VALUES(?,?,?,?)',
               (name, digest, len(rows), imported_at))
    return {'rows': len(rows), 'sha256': digest, 'kind': kind}


def _reconcile_panel_stories(db):
    """Before native panel edits updated both, only replay a demonstrable latest user body edit."""
    key = 'panel_event_story_v1'
    if db.execute('SELECT 1 FROM meta WHERE key=?', (key,)).fetchone():
        return

    rows = db.execute("""SELECT e.event_id,m.body,e.payload_json,v.time,v.operation_reason,s.lan_edited,
               e.story,v.old_content
        FROM events e JOIN memories m ON e.memory_id=m.id JOIN sidecar_state s ON s.memory_id=m.id
        JOIN versions v ON v.seq=(SELECT MAX(h.seq) FROM versions h WHERE h.memory_id=m.id
            AND EXISTS (SELECT 1 FROM json_each(h.fields_json) WHERE value='body'))
        WHERE m.is_deleted=0 AND m.is_tombstone=0 AND s.lan_edited IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM json_each(v.fields_json) WHERE value='story')
          AND e.status IS NOT 'merged' AND e.story IS NOT m.body""")
    edits = []
    for event_id, body, raw, stamp, reason, mark, story, prior in rows:
        if not (reason or '').endswith((' edited this memory in the memory page.',
                                       ' restored an earlier version on the memory page.')):
            continue
        # The old editor could show a head/tail projection. Never discard its unseen middle.
        _, original = parse_frontmatter(prior or '')
        if ' '.join(original.split()) != ' '.join((story or '').split()):
            if not story or original.count(' … ') != 1 or body.count(' … ') != 1:
                continue  # No exact correspondence: retain both pieces of evidence untouched.
            left, right = original.split(' … ')
            new_left, new_right = body.split(' … ')
            if not left or not right or not story.startswith(left) or not story.endswith(right):
                continue
            body = new_left + story[len(left):-len(right)] + new_right
        version, marked = record_time(stamp), record_time(mark)
        saved = record_time(json.loads(raw or '{}').get('last_story_at'))
        # Old versions used second precision, their matching panel receipt recorded microseconds.
        if version and marked and version == marked.replace(microsecond=0):
            version = marked
        if version and (not saved or version.astimezone() > saved.astimezone()):
            edits.append((body, event_id))
    if edits:
        brain_writer.verify_trusted_digest(db)
        db.executemany('UPDATE events SET story=? WHERE event_id=?', edits)
        brain_writer.apply_digest(db)
    db.execute('INSERT INTO meta(key,value) VALUES(?,?)', (key, '1'))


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


def pending_review(row):
    items = row.get('items') or [{'kind': 'update', 'id': row.get('memory_id'),
             'ref': row.get('ref') or f"update:{row.get('memory_id') or ''}",
             'draft': row.get('draft'), 'seen': row.get('seen'), 'dismissed_at': row.get('dismissed_at'),
             'problem': 'fact_mismatch', 'what': 'fact_mismatch'}]
    return {**row, 'kind': 'manual-review', 'items': items}


def migrate_experience_reviews(store, role):
    """Normalize old draft/receipt shapes on startup, with a byte-exact restorable copy."""

    name = f'{role}/{REVIEW_LEDGER}'
    path = Path(store.root) / name
    if not path.exists() and not (path.parent / FAILURE_LEDGER).exists():
        return True
    with store.mutex:
        rows = store.read_incremental(name)
        old = {'deferred-update', 'deferred-applied', 'deferred-conflict', 'update-pending-review'}
        try:
            failures = {legacy_failure_ref(r): r for r in store.read(f'{role}/{FAILURE_LEDGER}')
                        if isinstance(r.get('draft'), str) and r['draft'].strip()}
        except (OSError, UserError):
            logging.getLogger(__name__).warning('Legacy experience failure ledger preserved; repair it to retry draft migration')
            return False
        if not failures and not any(row.get('kind') in old for row in rows):
            return True
        # Explicit recovery-state always outranked an old deferred receipt, regardless of order.
        states = {(r.get('source_key'), r.get('ref')) for r in rows if r.get('kind') == 'recovery-state'}
        rewritten = []
        for row in rows:
            kind = row.get('kind')
            if kind == 'deferred-update':
                if not (key := row.get('deferred_key')):
                    continue  # The original bytes are retained in the archive.
                item = {'kind': 'update', 'id': row.get('memory_id'), 'ref': 'deferred',
                        'draft': row.get('text'), 'seen': row.get('seen'), 'deferred': True}
                row = {**row, 'kind': 'manual-review', 'source_key': key, 'items': [item], 'legacy': True}
            elif kind == 'update-pending-review':
                row = pending_review(row)
            elif kind in ('deferred-applied', 'deferred-conflict'):
                key = row.get('deferred_key')
                if (key, 'deferred') in states:
                    continue
                row = {'kind': 'recovery-state', 'source_key': key, 'ref': 'deferred',
                       'status': 'recovered' if kind == 'deferred-applied' else 'historical',
                       'time': row.get('time') or ''}
            if kind in ('deferred-update', 'update-pending-review'):
                # Keep the draft only inside the review, so dismissing it actually removes it.
                row = {k: v for k, v in row.items() if k not in ('text', 'draft', 'seen')}
            if not row.get('source_key') and failures:
                if row.get('kind') == 'recovery-state' and (f := failures.get(row.get('ref'))):
                    row = {**row, 'source_key': f.get('source_key') or ''}
                if row.get('kind') == 'manual-review' and any(
                        isinstance(i, dict) and i.get('ref') in failures for i in row.get('items') or []):
                    for i, item in enumerate(row['items']):
                        if not isinstance(item, dict):
                            continue
                        f = failures.get(item.get('ref')) or {}
                        key = item.get('ref') or f"{row.get('time') or ''}:{i}"
                        rewritten.append({**row, 'items': [{**item, 'ref': key, 'entry_index': item.get('entry_index', i)}],
                                          'source_key': f.get('source_key') or '',
                                          'message_ids': f.get('message_ids') or row.get('message_ids') or []})
                    continue
            rewritten.append(row)
        known = {i.get('ref') for r in rewritten if r.get('kind') == 'manual-review'
                 for i in r.get('items') or [] if isinstance(i, dict)}
        for ref, f in failures.items():
            if ref in known:
                continue
            item = {k: f.get(k) for k in ('id', 'title', 'continues', 'seen', 'entry_index', 'model', 'draft', 'what')}
            item.update(ref=ref, kind=f.get('kind') or ('update' if f.get('id') else 'entry'),
                        problem=f.get('problem') or f.get('what') or 'legacy failure', failure_time=f.get('time'))
            rewritten.append({'kind': 'manual-review', 'legacy': True, 'time': f.get('time'), 'items': [item],
                              'source_key': f.get('source_key') or '', 'covers': f.get('covers') or [],
                              'message_ids': f.get('message_ids') or []})
        if rewritten == rows:
            return True
        if path.exists():
            raw = path.read_bytes()
            backup = path.parent / 'archive' / (REVIEW_ARCHIVE_PREFIX + sha256_hex(raw)[:16]) / path.name
            atomic_write_bytes(backup, raw)
        atomic_write_bytes(path, b''.join((json.dumps(r, ensure_ascii=False) + '\n').encode() for r in rewritten))
    return True


def _migrate_experience_revisions(db, store, role):
    event_key, card_key = 'experience_event_receipts_v1', 'experience_card_receipts_v1'
    done = {r[0] for r in db.execute('SELECT key FROM meta WHERE key IN (?,?)', (event_key, card_key))}
    if len(done) == 2:
        return
    receipts, cards = [], {}
    for row in store.read_incremental(f'{role}/{REVIEW_LEDGER}'):
        event_id, key, mid = row.get('event_id'), row.get('source_key'), row.get('memory_id')
        if row.get('kind') != 'update' or not isinstance(key, str) or not key:
            continue
        if not event_id and mid and card_key not in done and isinstance(row.get('source'), dict):
            cards.setdefault(mid, []).append(row)
        elif (event_key not in done and isinstance(event_id, str) and event_id
              and db.execute('SELECT 1 FROM events WHERE event_id=?', (event_id,)).fetchone()
              and not brain_events.revision_recorded(db, key)):
            receipts.append({'event_id': event_id, 'memory_id': mid, 'source_key': key, 'at': row.get('time')})

    # Only pair complete, ordered histories. Never guess which version a missing receipt belonged to.
    for mid, updates in cards.items():
        versions = db.execute("""SELECT seq FROM versions WHERE memory_id=? AND operation_reason='经历整理：按后来的变化重写'
            AND EXISTS (SELECT 1 FROM json_each(fields_json) WHERE value='body') ORDER BY seq""", (mid,)).fetchall()
        if len(versions) != len(updates):
            continue
        for row, (seq,) in zip(updates, versions):
            if not brain_events.revision_recorded(db, row['source_key']):
                receipts.append({'memory_id': mid, 'source_key': row['source_key'], 'at': row.get('time'),
                                 'version_seq': seq, 'source': {k: v for k, v in row['source'].items() if k != 'versions'}})
    if receipts:
        brain_writer.verify_trusted_digest(db)
        for receipt in receipts:
            brain_events.append_ledger(db, 'event-revision', {
                **receipt, 'state': 'done', 'legacy': True,
                'revision_id': 'legacy-experience:' + sha256_hex(receipt['source_key'])[:16]})
        brain_writer.apply_digest(db)
    db.executemany('INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)', [(event_key, '1'), (card_key, '1')])


def _promote_event_history(db, *, imported=False):
    """Match an old timeline original to its exact card history once, not whenever Lan opens it."""
    marker = 'event_history_v1'
    if not imported and db.execute('SELECT 1 FROM meta WHERE key=?', (marker,)).fetchone():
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


def migrate_role(store, role, archive_root=None):
    """Import the exact bytes archived, then retire the old live files."""

    role_dir = Path(store.root) / role
    db_path = role_dir / 'brain.db'
    if not db_path.is_file():
        return {'migrated_files': 0, 'rows': 0}
    kinds = {'events.jsonl': 'events', 'event-stages.jsonl': 'event-stages',
             **brain_events.EVENT_LEDGER_FILES, brain_events.EVENT_STATE_FILE: 'event-state'}
    with write_lock(store, role), closing(sqlite3.connect(db_path, timeout=30)) as db:
        draft = role_dir / (brain_events.PENDING_DIGEST + '.json')
        legacy_draft = draft.read_bytes() if draft.is_file() else None
        files = {name: path.read_bytes() for name in kinds if (path := role_dir / name).is_file()}
        brain_writer.ensure_schema(db)
        reconcile_sidecar_state(db)
        compact_cards(db)
        stamp = time.strftime('%Y-%m-%dT%H:%M:%S%z')
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("CREATE INDEX IF NOT EXISTS versions_memory_time ON versions(memory_id,time)")
            db.execute("CREATE INDEX IF NOT EXISTS pending_deletes ON delete_requests(memory_id) WHERE status='pending'")
            db.execute("CREATE INDEX IF NOT EXISTS events_memory ON events(memory_id)")
            db.execute("CREATE INDEX IF NOT EXISTS stages_owner ON event_stages(event_id)")
            db.execute("DROP INDEX IF EXISTS versions_memory")  # the covering index has the same leftmost key
            if (not db.execute("SELECT 1 FROM meta WHERE key='experience_reviews_v1'").fetchone()
                    and migrate_experience_reviews(store, role)):
                db.execute("INSERT INTO meta(key,value) VALUES('experience_reviews_v1','1')")
            _repair_legacy_visibility(db)
            if brain_writer.migrate_continuations(db):
                brain_writer.apply_digest(db)
            event_tables = {'event_ledger', 'event_ledger_imports', 'event_state'}
            if (files or any(not columns.keys() <= brain_events._columns(db, table) for table, columns in
                             (('events', brain_events.EVENT_COLUMNS), ('event_stages', brain_events.STAGE_COLUMNS)))
                    or not event_tables <= {row[0] for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}):
                brain_writer.verify_trusted_digest(db)
                brain_events.ensure_schema(db, commit=False)
                brain_writer.apply_digest(db)
            db.execute(brain_events.REVISION_INDEX)
            _compact_event_extensions(db)
            manifest = {}
            if files:
                brain_writer.verify_trusted_digest(db)
                manifest = {name: _import_file(db, name, kinds[name], raw, stamp) for name, raw in files.items()}
                brain_writer.apply_digest(db)
            if legacy_draft is not None:
                # A crash after commit can leave an identical copy. Never replace a different batch.
                saved, = _read_records(legacy_draft, draft.name, state=True)
                current = brain_events.read_state(db, brain_events.PENDING_DIGEST)
                if current and current != saved:
                    raise ValueError('Conflicting pending experience batches')
                brain_writer.verify_trusted_digest(db)
                brain_events.write_state(db, brain_events.PENDING_DIGEST, saved)
                brain_writer.apply_digest(db)
            _reconcile_panel_stories(db)
            _promote_event_history(db, imported='event-versions.jsonl' in files)
            _migrate_experience_revisions(db, store, role)
            index_library_text(db)
        if legacy_draft is not None and draft.read_bytes() == legacy_draft:
            draft.unlink()
        if not manifest:
            return {'migrated_files': 0, 'rows': 0}

        archive = Path(archive_root) if archive_root else _archive_dir(role_dir)
        total = sum(row['rows'] for row in manifest.values())
        for name, raw in files.items():
            target = archive / name
            if target.exists():
                os.chmod(target, 0o600)
            atomic_write_bytes(target, raw, mode=0o444)
        atomic_write_bytes(archive / 'manifest.json', json.dumps(
            {'time': stamp, 'files': manifest, 'character_id': role, 'rows': total},
            ensure_ascii=False, indent=1, sort_keys=True).encode('utf-8'))
        for name, raw in files.items():
            source = role_dir / name
            if source.is_file() and source.read_bytes() == raw:
                source.unlink()
    return {'migrated_files': len(manifest), 'rows': total, 'archive': str(archive)}
