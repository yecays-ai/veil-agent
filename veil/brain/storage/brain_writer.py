"""Transactional writes to the authoritative Brain SQLite store.

Three outcomes are explicit: saved (memory, version/state, vector and journal committed),
saved_index_pending (memory committed, embedding failed and retried later) and failed (nothing
committed). A hard delete keeps only a minimal tombstone, never the body or quotes.
"""
from __future__ import annotations

import array
from contextlib import closing, contextmanager
import hashlib
import json
import sqlite3
import time
import uuid

from veil.brain.storage import brain_events
from veil.brain.storage.brain_read import effective_memory_body, header_value, raw_markdown
from veil.brain.storage.primitives import (
    ACTIVE_MEMORY_SQL, DIGEST_TABLES, MERGED_MEMORY_LIMIT_BYTES, digest_matches, memory_edit_revision, sha256_hex as _sha, split_frontmatter, table_fingerprints,
)

SCHEMA_ADDITIONS = ("ALTER TABLE memories ADD COLUMN vector_state TEXT NOT NULL DEFAULT 'ready'",)
TABLE_NAMES = ('tombstones', 'delete_requests', 'write_journal')
TABLE_DDLS = (
    'CREATE TABLE IF NOT EXISTS tombstones(memory_id TEXT PRIMARY KEY, deleted_at TEXT, reason_hash TEXT)',
    'CREATE TABLE IF NOT EXISTS delete_requests(request_id TEXT PRIMARY KEY, memory_id TEXT, reason TEXT, status TEXT, created_at TEXT, raw_json TEXT)',
    'CREATE TABLE IF NOT EXISTS write_journal(seq INTEGER PRIMARY KEY, time TEXT, operation TEXT, memory_id TEXT, detail_json TEXT, status TEXT)',
)
SOURCES_KEPT = 20
EMBEDDING_MODEL_META = 'embedding_model'


class MemoryCapacityError(ValueError):
    pass


def _check_capacity(body, previous=''):
    if len(body.encode('utf-8')) > max(MERGED_MEMORY_LIMIT_BYTES, len(previous.encode('utf-8'))):
        raise MemoryCapacityError('记忆正文超出容量，未保存。请精简内容或另记一条。')


class WriteConflict(Exception):
    """The memory changed since the caller read it; nothing was written."""


def _rolled_back(connection, exc):
    if not connection.in_transaction:
        return
    try:
        connection.rollback()
    except sqlite3.Error:
        return
    try:
        exc.not_sent = True
    except (AttributeError, TypeError):
        pass
    return exc


@contextmanager
def _write_tx(connection):
    try:
        connection.execute('BEGIN IMMEDIATE')
        yield
        apply_digest(connection)
        connection.commit()
    except Exception as exc:
        _rolled_back(connection, exc)
        raise


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def verify_trusted_digest(connection):
    row = connection.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
    if not row or not digest_matches(connection, row[0]):
        raise sqlite3.DatabaseError('Brain migration does not match the trusted fingerprint')


def ensure_schema(connection):
    need_vs = 'vector_state' not in {r[1] for r in connection.execute('PRAGMA table_info(memories)')}
    present = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not need_vs and all(n in present for n in TABLE_NAMES):
        if connection.in_transaction:
            connection.commit()
        return
    if connection.in_transaction:
        connection.commit()
    connection.execute('BEGIN IMMEDIATE')
    try:
        recorded = connection.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
        trusted = not recorded or digest_matches(connection, recorded[0])
        for ddl in TABLE_DDLS:
            connection.execute(ddl)
        if not trusted:
            verify_trusted_digest(connection)
        if need_vs:
            connection.execute(SCHEMA_ADDITIONS[0])
        try:
            apply_digest(connection)
        except sqlite3.Error:
            pass
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise


class _TrackedWrite(sqlite3.Connection):
    """SQL authorization reports modified tables without rewalking untouched rows."""

    def watch(self):
        self.touched, self.fingerprints = set(), None
        tables = set(DIGEST_TABLES)

        def capture(action, table, arg, database, _origin):
            if action == sqlite3.SQLITE_TRANSACTION:
                self.touched.clear()
                self.fingerprints = None
            if action == sqlite3.SQLITE_ALTER_TABLE and table == 'main':
                table, database = arg, 'main'
            elif action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                                sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE):
                return sqlite3.SQLITE_OK
            if database != 'main' or table not in tables or table in self.touched:
                return sqlite3.SQLITE_OK
            if not self.in_transaction:
                return sqlite3.SQLITE_DENY
            if self.fingerprints is None:
                self.fingerprints = json.loads(self.execute("SELECT value FROM meta WHERE key='digest'").fetchone()[0])
            if self.fingerprints.get(table) != table_fingerprints(self, (table,))[table]:
                return sqlite3.SQLITE_DENY
            self.touched.add(table)
            return sqlite3.SQLITE_OK

        self.set_authorizer(capture)


def connect_write(path, *, timeout=30):
    db = sqlite3.connect(path, timeout=timeout, factory=_TrackedWrite, cached_statements=0)
    try:
        row = db.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
        if not row or not row[0].startswith('{'):
            with db:
                db.execute('BEGIN IMMEDIATE')
                current = db.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
                stored = current[0] if current else None
                if stored and not stored.startswith('{'):
                    legacy = hashlib.sha256(b'[')
                    fingerprints = table_fingerprints(db, legacy=legacy)
                    legacy.update(b']')
                    if stored != legacy.hexdigest():
                        raise sqlite3.DatabaseError('Brain integrity fingerprint does not match the legacy baseline')
                    db.execute("UPDATE meta SET value=? WHERE key='digest'", (json.dumps(fingerprints, sort_keys=True),))
                elif not stored:
                    raise sqlite3.DatabaseError('Brain integrity fingerprint is missing')
        db.watch()
        return db
    except BaseException:
        db.close()
        raise


def apply_digest(connection):
    if isinstance(connection, _TrackedWrite):
        if not connection.touched:
            return
        value = json.dumps({**connection.fingerprints, **table_fingerprints(connection, connection.touched)}, sort_keys=True)
    else:
        value = json.dumps(table_fingerprints(connection), sort_keys=True)
    connection.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('digest', ?)", (value,))


def refresh_digest(connection):
    apply_digest(connection)
    connection.commit()


def new_id(connection):
    for _ in range(20):
        mid = uuid.uuid4().hex[:12]
        if not connection.execute('SELECT 1 FROM memories WHERE id=?', (mid,)).fetchone():
            return mid
    raise RuntimeError('could not allocate a memory id')


def card_storage(raw, body):
    parts = split_frontmatter(raw)
    return ''.join(parts[:-1]).encode('utf-8') if parts is not None and parts[-1] == body else raw


def _with_metadata(raw, values, *, body=None):
    parts = split_frontmatter(raw)
    if parts is None:
        return raw if body is None else _with_metadata(body, values)
    bom, opening, header, closing, rest = parts
    wanted = {k: ('true' if v else 'false') if k == 'pinned' else header_value(v) for k, v in values.items() if v is not None}
    lines = header.splitlines(keepends=True)
    newline = '\r\n' if '\r\n' in (lines[0] if lines else '') else '\n'
    seen, out = set(), []
    for line in lines:
        content = line.rstrip('\r\n')
        key = content.partition(':')[0].strip()
        if key in wanted:
            out.append(f'{key}: {wanted[key]}{line[len(content):]}')
            seen.add(key)
        else:
            out.append(line)
    out.extend(f'{k}: {v}{newline}' for k, v in wanted.items() if k not in seen)
    return bom + opening + ''.join(out) + closing + (rest if body is None else body)


def _valid_vector(values):
    if not values:
        return None
    try:
        packed = array.array('f', list(values))
    except (TypeError, ValueError, OverflowError):
        return None
    return list(packed) if packed else None


def embedding_model_of(embedder):
    owner = getattr(embedder, '__self__', None)
    model = getattr(owner, 'model', None) if owner is not None else None
    return str(model).strip() if model else ''


def _meta_model(connection):
    try:
        row = connection.execute('SELECT value FROM meta WHERE key=?', (EMBEDDING_MODEL_META,)).fetchone()
    except sqlite3.OperationalError:
        return ''
    return str((row[0] if row else '') or '').strip()


def _vector_compat(connection, vector, state, model):
    if vector is None or state != 'ready':
        return vector, state, ''
    stored = _meta_model(connection)
    if model and stored and model != stored:
        return None, 'pending', 'embedding_model_mismatch'
    if model and not stored:
        try:
            connection.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)', (EMBEDDING_MODEL_META, model))
        except sqlite3.OperationalError:
            pass
    return vector, state, ''


def _vector(body, vector, embedder):
    if vector is not None:
        values = _valid_vector(vector)
        return (values, 'ready') if values else (None, 'pending')
    if embedder is None:
        return None, 'pending'
    try:
        values = _valid_vector(embedder(body))
    except Exception:
        values = None
    return (values, 'ready') if values else (None, 'pending')


def _journal(connection, operation, memory_id, detail, status):
    return connection.execute(
        'INSERT INTO write_journal(time, operation, memory_id, detail_json, status) VALUES(?,?,?,?,?)',
        (now(), operation, memory_id, json.dumps(detail, ensure_ascii=False, sort_keys=True), status)).lastrowid


def _saved_memory(db, operation, key, body_sha, state, rejected, **updated):
    detail = {'body_sha256': body_sha, 'vector_state': state, **({'vector_rejected': rejected} if rejected else {})}
    _journal(db, operation, key, detail, state)
    return {'status': 'saved' if state == 'ready' else 'saved_index_pending', 'memory_id': key,
            'vector_state': state, 'vector_rejected': rejected, **updated}


def apply_create_memory(connection, record, *, vector=None, state='pending', embedder_model=''):
    body = record.get('body') or ''
    if not body.strip():
        raise ValueError('empty memory body')
    _check_capacity(body)
    vector, state, rejected = _vector_compat(connection, vector, state, embedder_model)
    mid, body_sha, title, created = record.get('id') or new_id(connection), _sha(body), record.get('title') or '', record.get('created') or now()
    connection.execute(
        'INSERT INTO memories(id,bucket,file_rel,title,name,body,body_sha256,raw_markdown,raw_sha256,frontmatter_raw,'
        'frontmatter_json,created,last_active,type,importance,domain_json,tags_json,why_remembered,meaning,'
        'is_hidden,is_tombstone,is_deleted,pinned,extra_json,vector_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (mid, record.get('bucket') or 'dynamic', record.get('file_rel') or f'dynamic/{mid}.md', title, title, body,
         body_sha, b'', '', '', '{}', created, created, record.get('type') or 'dynamic', record.get('importance') or 5,
         json.dumps(record.get('domain') or [], ensure_ascii=False), json.dumps(record.get('tags') or [], ensure_ascii=False),
         record.get('why_remembered') or '', record.get('meaning') or '', int(bool(record.get('hidden'))), 0, 0,
         int(bool(record.get('pinned'))), '{}', state))
    if vector:
        _store_vector(connection, mid, body_sha, vector)
    return _saved_memory(connection, 'create', mid, body_sha, state, rejected)


def apply_update_memory(connection, memory_id, changes, *, vector=None, state=None, operation_reason='',
                        archive_raw=False, embedder_model='', event_id='', restoring=False):
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute('SELECT id,title,type,created,importance,pinned,why_remembered,meaning,body,raw_markdown,vector_state '
                         'FROM memories WHERE id=? AND is_deleted=0 AND is_tombstone=0', (memory_id,)).fetchone()
    if row is None:
        raise KeyError(memory_id)
    old_body = row['body']
    card = row['raw_markdown']
    old_state = row['vector_state']
    changes = dict(changes)
    why_remembered = changes.get('why_remembered') or ''
    previous = effective_memory_body(connection, memory_id, old_body) if event_id and 'body' in changes else old_body
    if changes.get('body') == old_body and previous == old_body:
        changes.pop('body', None)
    body_changed = 'body' in changes
    body = changes.get('body', old_body)
    if not isinstance(body, str) or not body.strip():
        raise ValueError('empty memory body')

    if body_changed and not restoring:
        _check_capacity(body, previous)
    eff_state = (state or 'pending') if body_changed else old_state
    rejected = ''
    if body_changed:
        vector, eff_state, rejected = _vector_compat(connection, vector, eff_state, embedder_model)
    if not changes:
        return {
            'status': 'saved' if old_state == 'ready' else 'saved_index_pending',
            'memory_id': memory_id,
            'vector_state': old_state,
            'changed': False,
        }

    # Snapshot the pre-edit body/card into versions before updating memories so rollback is always atomic.
    fields = sorted(changes)
    if event_id:
        fields.append(f'event:{event_id}')
    archived_old = (raw_markdown(row) or old_body) if archive_raw or previous != old_body else old_body
    snapshots = [archived_old]
    if previous != old_body:
        fields.append('story')
        snapshots.append(_with_metadata(archived_old, {}, body=previous))
    for snapshot in snapshots:
        version = connection.execute(
            'INSERT INTO versions(memory_id,time,operation_reason,why_remembered,fields_json,old_content,old_sha256) '
            'VALUES(?,?,?,?,?,?,?)',
            (memory_id, now(), operation_reason[:500], why_remembered[:500], json.dumps(fields), snapshot, _sha(snapshot)),
        )
    body_sha, raw_hash = _sha(body), ''
    if card != b'':
        metadata = {k: changes[k] for k in ('title', 'importance', 'pinned', 'why_remembered') if k in changes}
        if isinstance(card, bytes) and not metadata:
            raw_hash = _sha(card + body.encode('utf-8'))
        else:
            raw = _with_metadata(card.decode('utf-8') if isinstance(card, bytes) else card, metadata,
                                 body=body if isinstance(card, bytes) or body_changed else None)
            card, raw_hash = card_storage(raw, body), _sha(raw)
    connection.execute(
        'UPDATE memories SET body=?,body_sha256=?,raw_markdown=?,raw_sha256=?,title=COALESCE(?,title),importance=COALESCE(?,importance),'
        'pinned=COALESCE(?,pinned),why_remembered=COALESCE(?,why_remembered),vector_state=COALESCE(?,vector_state) WHERE id=?',
        (body, body_sha, card, raw_hash, changes.get('title'), changes.get('importance'), changes.get('pinned'),
         changes.get('why_remembered'), eff_state if body_changed else None, memory_id))
    if body_changed and eff_state == 'ready' and vector:
        _store_vector(connection, memory_id, body_sha, vector)
    elif body_changed:
        connection.execute('DELETE FROM vectors WHERE memory_id=?', (memory_id,))
    return _saved_memory(connection, 'update', memory_id, body_sha, eff_state, rejected,
                         changed=True, body_changed=body_changed, version_seq=version.lastrowid)


def retire_card_revisions(db, mid, removed):
    """Use the same source-specific undo as event memories."""
    rows = db.execute("SELECT payload_json FROM event_ledger WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id DESC",
                      (json.dumps(removed),))
    revisions = [json.loads(raw) for raw, in rows]
    db.executemany("UPDATE event_ledger SET payload_json=json_set(payload_json,'$.state','superseded') WHERE id=?",
                   [(seq,) for seq in removed])
    changes = brain_events.undo_revisions(db, mid, revisions)
    if changes:
        saved = apply_update_memory(db, mid, changes, operation_reason='原消息已变更', archive_raw=True)
        if saved.get('body_changed'):
            db.execute("UPDATE event_ledger SET payload_json=json_set(payload_json,'$.rollback_seq',?) WHERE id=?",
                       (saved['version_seq'], removed[0]))


def _store_vector(connection, memory_id, body_sha, values):
    blob = array.array('f', values).tobytes()
    connection.execute('INSERT OR REPLACE INTO vectors(memory_id,dim,vector,vector_sha256,updated_at,content_hash) VALUES(?,?,?,?,?,?)',
                       (memory_id, len(values), blob, _sha(blob), now(), body_sha))


def _check_expected_sha(connection, memory_id, expected_sha256, *, story=None, require_full=False):
    if not expected_sha256 and not require_full:
        return
    row = connection.execute('SELECT body, body_sha256, title, why_remembered FROM memories WHERE id=?', (memory_id,)).fetchone()
    current = None
    if row is not None:
        projection, stored_sha, title, why = row
        body = story or projection or ''
        if require_full and body != projection and not expected_sha256.startswith('v2:'):
            raise WriteConflict(memory_id)
        if not expected_sha256:
            return
        current = (memory_edit_revision(body, title, why) if expected_sha256.startswith('v2:')
                   else (stored_sha if body == projection and stored_sha else _sha(body)))
    if current != expected_sha256:
        raise WriteConflict(memory_id)


def apply_set_state(db, key, *, archived, reason=''):
    if not db.execute('SELECT 1 FROM memories WHERE id=? AND NOT is_deleted AND NOT is_tombstone', (key,)).fetchone():
        raise KeyError(key)
    bucket, kind = ('archive', 'archived') if archived else ('dynamic', 'dynamic')
    if not archived:
        _sidecar(db, key, 'restored')
    db.execute('UPDATE memories SET bucket=?,type=?,deleted_at=CASE WHEN ? THEN deleted_at END WHERE id=?',
               (bucket, kind, archived, key))
    _sidecar(db, key, 'archived' if archived else 'unarchived')
    if not archived:
        db.execute('UPDATE sidecar_state SET merged_into=NULL WHERE memory_id=?', (key,))
    _journal(db, 'state', key, {'archived': archived, 'deleted': None if archived else False, 'reason_hash': _sha(reason)[:16]}, 'saved')


def _sidecar(db, memory_id, kind, raw=None, *, when=None, target=None, via=None):
    db.execute('INSERT INTO sidecar_events(memory_id,kind,time,to_id,via,raw_json) VALUES(?,?,?,?,?,?)',
               (memory_id, kind, when or now(), target, via,
                json.dumps({'memory_id': memory_id, 'kind': kind} if raw is None else raw, ensure_ascii=False, sort_keys=True)))


def _store_state(db, memory_id, **fields):
    row = {'links_json': '[]', 'sources_json': '[]', **fields}
    db.execute(f"INSERT INTO sidecar_state(memory_id,{','.join(row)}) VALUES({','.join('?' for _ in range(len(row) + 1))}) "
               'ON CONFLICT(memory_id) DO UPDATE SET ' + ','.join(f'{c}=excluded.{c}' for c in fields), (memory_id, *row.values()))


def save_sidecar(connection, row):
    with _write_tx(connection):
        if row.get('kind') in ('link', 'unlink'):
            migrate_continuations(connection)
        apply_sidecar(connection, row)


def apply_sidecar(db, row):
    kind, key, when = row.get('kind'), row.get('memory_id'), row.get('time') or now()
    target = row.get('to') if isinstance(row.get('to'), str) else (row.get('merged_into') if isinstance(row.get('merged_into'), str) else None)
    if kind != 'link':
        _sidecar(db, key, kind, row, when=when, target=target, via=row.get('via'))
    if kind in ('lock', 'locked', 'unlock', 'unlocked'):
        _store_state(db, key, locked=int(kind in ('lock', 'locked')))
    elif kind in ('link', 'unlink') and isinstance(row.get('to'), str):
        _set_link(db, key, row['to'], present=kind == 'link')
    elif kind == 'lan_edit':
        _store_state(db, key, lan_edited=when, peter_after_lan=None)
    elif kind in ('peter_after_lan', 'seen'):
        _store_state(db, key, peter_after_lan=when if kind == 'peter_after_lan' else None)
    elif kind == 'source' and isinstance(row.get('via'), str):
        add_source(db, key, row['via'], when)
    elif kind in ('merged', 'merged_into') and target:
        _store_state(db, key, merged_into=target)
    elif kind == 'unarchived':
        db.execute('UPDATE sidecar_state SET merged_into=NULL WHERE memory_id=?', (key,))


def save_delete_request(connection, row):
    req = {**row, 'created_at': row.get('created_at') or now()}
    with _write_tx(connection):
        connection.execute(
            'INSERT INTO delete_requests(request_id,memory_id,reason,status,created_at,raw_json) VALUES(?,?,?,?,?,?) '
            'ON CONFLICT(request_id) DO UPDATE SET status=excluded.status, raw_json=excluded.raw_json',
            (req['request_id'], req.get('memory_id'), req.get('reason'), req['status'], req['created_at'], json.dumps(req, ensure_ascii=False)))


def confirm_delete_pending(connection, memory_id):
    request_id = 'confirmed:' + memory_id
    if connection.execute('SELECT 1 FROM tombstones WHERE memory_id=?', (memory_id,)).fetchone():
        with _write_tx(connection):
            connection.execute('DELETE FROM delete_requests WHERE request_id=?', (request_id,))
        return False
    save_delete_request(connection, {'request_id': request_id, 'memory_id': memory_id, 'status': 'pending'})
    return True


def _erase_memory(connection, memory_id, tables):
    keys = set()
    if 'events' in tables and 'event_stages' in tables and connection.execute(
            "SELECT 1 FROM pragma_table_info('event_stages') WHERE name='payload_json'").fetchone():
        keys = {r[0] for r in connection.execute(
            "SELECT json_extract(s.payload_json,'$.source_key') FROM event_stages s "
            "JOIN events e USING(event_id) WHERE e.memory_id=?", (memory_id,))}
    if 'event_ledger' in tables and 'events' in tables:
        keys.update(k for k, in connection.execute(
            "SELECT json_extract(payload_json,'$.source_key') FROM event_ledger WHERE kind='event-revision' "
            "AND (memory_id=? OR event_id IN (SELECT event_id FROM events WHERE memory_id=?))", (memory_id, memory_id)))
    if 'event_state' in tables:
        pending = brain_events.read_state(connection, 'experience-pending')
        if pending.get('decisions'):
            pending['decisions'] = [d for d in pending['decisions']
                                    if memory_id not in (d.get('id'), d.get('continues'))
                                    and f"{d.get('source_key')}:entry:{d.get('entry_index', 0)}" not in keys]
            brain_events.write_state(connection, 'experience-pending', pending)
    for table in ('vectors', 'versions', 'relations', 'sources', 'quotes', 'sidecar_state', 'sidecar_events',
                  'experience_recoveries', 'memory_activation', 'memory_delivery_events',
                  'memory_delivery_receipts', 'memory_importance_proposals'):
        if table in tables:
            connection.execute(f'DELETE FROM {table} WHERE memory_id=?', (memory_id,))
    if connection.execute("SELECT 1 FROM pragma_table_info('event_stages') WHERE name='payload_json'").fetchone():
        connection.execute("UPDATE event_stages SET payload_json=json_remove(payload_json,'$.related_memory_id') "
                           "WHERE state='pending' AND json_extract(payload_json,'$.related_memory_id')=?", (memory_id,))
    if 'relations' in tables:
        connection.execute("DELETE FROM relations WHERE type='continuation' AND target_id=?", (memory_id,))
    if 'delete_requests' in tables:
        req_rows = connection.execute(
            'SELECT request_id,status,created_at FROM delete_requests WHERE memory_id=?',
            (memory_id,),
        ).fetchall()
        for req_id, status, created_at in req_rows:
            cleaned = json.dumps(
                {'request_id': req_id, 'memory_id': memory_id, 'reason': '', 'status': status, 'created_at': created_at},
                ensure_ascii=False, sort_keys=True,
            )
            connection.execute('UPDATE delete_requests SET reason=?,raw_json=? WHERE request_id=?', ('', cleaned, req_id))
    owned = (" AND (kind!='stage-evidence' OR NOT EXISTS (SELECT 1 FROM event_stages s WHERE s.stage_id=event_ledger.stage_id))"
             if 'event_stages' in tables else '')
    if 'event_ledger' in tables:
        connection.execute('DELETE FROM event_ledger WHERE memory_id=?' + owned, (memory_id,))
    if 'events' in tables:
        owned_events = {r[0] for r in connection.execute('SELECT event_id FROM events WHERE memory_id=?', (memory_id,))}
        if 'event_sources' in tables:
            # Retire a previously cleared shared event only when its final link is removed.
            owned_events.update(r[0] for r in connection.execute(
                "SELECT e.event_id FROM events e JOIN event_sources s USING(event_id) "
                "WHERE e.memory_id IS NULL AND s.memory_id=? AND NOT EXISTS "
                "(SELECT 1 FROM event_sources t WHERE t.event_id=e.event_id AND t.memory_id!=?)",
                (memory_id, memory_id)))
            connection.execute('DELETE FROM event_sources WHERE memory_id=?', (memory_id,))
        for eid in owned_events:
            if 'event_ledger' in tables:
                connection.execute('DELETE FROM event_ledger WHERE event_id=?' + owned, (eid,))
                if 'event_stages' in tables:
                    connection.execute(
                        "DELETE FROM event_ledger WHERE kind='stage-evidence' "
                        "AND stage_id IN (SELECT stage_id FROM event_stages WHERE event_id=?)",
                        (eid,),
                    )
            if 'event_stages' in tables:
                connection.execute('DELETE FROM event_stages WHERE event_id=?', (eid,))
            if 'event_sources' in tables and connection.execute('SELECT 1 FROM event_sources WHERE event_id=?', (eid,)).fetchone():
                connection.execute('UPDATE events SET memory_id=NULL WHERE event_id=?', (eid,))
                if connection.execute("SELECT 1 FROM pragma_table_info('events') WHERE name='payload_json'").fetchone():
                    connection.execute("""UPDATE events SET story=NULL,title=NULL,status='closed',story_source=NULL,
                        payload_json='{"closed_reason":"owner_deleted"}',sources_json=NULL,source_parts_json=NULL
                        WHERE event_id=?""", (eid,))
            else:
                connection.execute('DELETE FROM events WHERE event_id=?', (eid,))
    connection.execute('DELETE FROM memories WHERE id=?', (memory_id,))
    return sorted(k for k in keys if isinstance(k, str) and k.startswith('direct:'))


def _purge_library_postings(db, tables):
    for index in ('library_memories', 'library_events', 'library_event_stages'):
        if index in tables:
            db.execute(f"INSERT INTO {index}({index}) VALUES('optimize')")


def apply_restore_tombstones(path, markers):
    with closing(connect_write(path)) as connection:
        connection.execute('PRAGMA journal_mode=DELETE')
        ensure_schema(connection)
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        connection.execute('PRAGMA secure_delete=ON')
        with _write_tx(connection):
            for mid, deleted_at, reason_hash in markers:
                _erase_memory(connection, mid, tables)
                connection.execute('INSERT OR IGNORE INTO tombstones(memory_id,deleted_at,reason_hash) VALUES(?,?,?)', (mid, deleted_at, reason_hash))
            _purge_library_postings(connection, tables)


def hard_delete(connection, memory_id, reason=''):
    ensure_schema(connection)
    if not connection.execute('SELECT 1 FROM memories WHERE id=?', (memory_id,)).fetchone():
        with _write_tx(connection):
            connection.execute('DELETE FROM delete_requests WHERE request_id=?', ('confirmed:' + memory_id,))
        return {'status': 'missing', 'memory_id': memory_id}
    reason_hash = _sha(reason)[:16]
    connection.execute('PRAGMA secure_delete=ON')
    with _write_tx(connection):
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        erased = _erase_memory(connection, memory_id, tables)
        _purge_library_postings(connection, tables)
        connection.execute('INSERT OR REPLACE INTO tombstones(memory_id,deleted_at,reason_hash) VALUES(?,?,?)', (memory_id, now(), reason_hash))
        connection.execute('DELETE FROM delete_requests WHERE request_id=?', ('confirmed:' + memory_id,))
        _journal(connection, 'hard_delete', memory_id, {'reason_hash': reason_hash, 'source_keys': erased}, 'saved')
    return {'status': 'saved', 'memory_id': memory_id, 'tombstone': True}


def apply_merge_into(connection, source_id, target_id, reason=''):
    if source_id == target_id:
        raise ValueError('cannot merge a memory into itself')
    if not connection.execute('SELECT 1 FROM memories WHERE id=?', (target_id,)).fetchone():
        raise KeyError(target_id)
    if not connection.execute("UPDATE memories SET bucket='archive',type='archived' WHERE id=? AND is_deleted=0 AND is_tombstone=0", (source_id,)).rowcount:
        raise KeyError(source_id)
    _store_state(connection, source_id, merged_into=target_id)
    _sidecar(connection, source_id, 'merged_into', {'memory_id': source_id, 'kind': 'merged_into', 'to': target_id, 'reason_hash': _sha(reason)[:16]})
    _journal(connection, 'merge', source_id, {'target': target_id}, 'saved')


PENDING_VECTORS = f"FROM memories m WHERE m.vector_state='pending' AND {ACTIVE_MEMORY_SQL}"


def retry_pending_vectors(open_db, embedder, *, model='', after=0):
    with open_db() as connection:
        ensure_schema(connection)
        total = connection.execute(f'SELECT count(*) {PENDING_VECTORS}').fetchone()[0]
        model, stored_model = str(model or '').strip() or embedding_model_of(embedder), _meta_model(connection)
        if total and stored_model and model and stored_model != model:
            return {'retried': 0, 'saved': 0, 'pending': total, 'cursor': after, 'blocked': 'embedding_model_mismatch',
                    'stored_model': stored_model, 'current_model': model}
        query = f'SELECT m.rowid,m.id {PENDING_VECTORS} AND m.rowid>? ORDER BY m.rowid LIMIT 11'
        rows = connection.execute(query, (after,)).fetchall() or (connection.execute(query, (0,)).fetchall() if after else [])
    saved = retried = 0
    for after, memory_id in rows:
        with open_db() as connection:
            row = connection.execute(f'SELECT m.body {PENDING_VECTORS} AND m.id=?', (memory_id,)).fetchone()
        if not row:
            continue
        body = row[0]
        retried += 1
        try:
            values = _valid_vector(embedder(body))
        except Exception as exc:
            if isinstance(exc, (TypeError, ValueError)) or getattr(exc, 'status_code', None) in (400, 413, 422):
                continue
            break
        if not values:
            continue
        try:
            with open_db() as connection, _write_tx(connection):
                if not connection.execute(f'SELECT 1 {PENDING_VECTORS} AND m.id=? AND m.body=?',
                                          (memory_id, body)).fetchone():
                    continue
                values, _, _ = _vector_compat(connection, values, 'ready', model)
                if not values:
                    continue
                _store_vector(connection, memory_id, _sha(body), values)
                connection.execute("UPDATE memories SET vector_state='ready' WHERE id=?", (memory_id,))
        except Exception:
            break
        saved += 1
    return {'retried': retried, 'saved': saved, 'pending': total - saved, 'cursor': after}


def prepare_embedding_reindex(connection, model):
    ensure_schema(connection)
    model = str(model or '').strip()
    if not model:
        raise ValueError('the new embedding model name is required')
    live = connection.execute('SELECT COUNT(*) FROM memories WHERE is_deleted=0 AND is_tombstone=0').fetchone()[0]
    with _write_tx(connection):
        cleared = connection.execute('SELECT COUNT(*) FROM vectors').fetchone()[0]
        connection.execute('DELETE FROM vectors')
        connection.execute("UPDATE memories SET vector_state='pending' WHERE is_deleted=0 AND is_tombstone=0")
        try:
            connection.execute('DELETE FROM meta WHERE key=?', (EMBEDDING_MODEL_META,))
        except sqlite3.OperationalError:
            pass
        detail = {'model': model, 'vectors_cleared': int(cleared), 'memories_marked_pending': int(live)}
        _journal(connection, 'reindex-vectors', '', detail, 'saved')
    return detail


def _state_list(db, key, field):
    row = db.execute(f'SELECT {field} FROM sidecar_state WHERE memory_id=?', (key,)).fetchone()
    try:
        return json.loads(row[0]) if row and row[0] else []
    except ValueError:
        return []


def add_source(connection, memory_id, via, when=None):
    sources = [*_state_list(connection, memory_id, 'sources_json'), {'time': when or now(), 'via': via}][-SOURCES_KEPT:]
    _store_state(connection, memory_id, sources_json=json.dumps(sources, ensure_ascii=False))


def migrate_continuations(db):
    key = 'continuations_v1'
    if db.execute('SELECT 1 FROM meta WHERE key=?', (key,)).fetchone():
        return
    verify_trusted_digest(db)
    db.execute("""INSERT INTO relations(memory_id,ord,target_id,type)
        SELECT s.memory_id, j.key + 1 + coalesce((SELECT max(ord) FROM relations WHERE memory_id=s.memory_id),-1),
               j.value,'continuation'
        FROM sidecar_state s JOIN json_each(CASE WHEN json_valid(s.links_json)
            THEN CASE WHEN json_type(s.links_json)='array' THEN s.links_json END END) j
        WHERE j.type='text' AND NOT EXISTS(SELECT 1 FROM tombstones WHERE memory_id IN (s.memory_id,j.value))
        ORDER BY s.memory_id,j.key""")
    db.execute("UPDATE sidecar_state SET links_json='[]' WHERE links_json!='[]'")
    db.execute("CREATE INDEX relations_continued_by ON relations(target_id,memory_id) WHERE type='continuation'")
    db.execute('INSERT INTO meta(key,value) VALUES(?,?)', (key, '1'))
    return True


def _set_link(connection, memory_id, target_id, *, present):
    args, where = (memory_id, target_id), " WHERE memory_id=? AND target_id=? AND type='continuation'"
    if present:
        connection.execute("INSERT OR IGNORE INTO sidecar_state(memory_id,links_json,sources_json) VALUES(?,'[]','[]')", (memory_id,))
        connection.execute("INSERT INTO relations(memory_id,ord,target_id,type) "
                           "SELECT ?,coalesce((SELECT max(ord)+1 FROM relations WHERE memory_id=?),0),?,'continuation' "
                           "WHERE NOT EXISTS (SELECT 1 FROM relations" + where + ')', (memory_id, memory_id, target_id, *args))
        _sidecar(connection, memory_id, 'link', {'memory_id': memory_id, 'kind': 'link', 'to': target_id})
    else:
        connection.execute('DELETE FROM relations' + where, args)
