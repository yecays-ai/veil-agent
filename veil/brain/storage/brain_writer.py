"""Transactional writes to the authoritative Brain SQLite store.

Three outcomes are explicit: saved (memory, version/state, vector and journal committed),
saved_index_pending (memory committed, embedding failed and retried later) and failed (nothing
committed). A hard delete keeps only a minimal tombstone, never the body or quotes.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import sqlite3
import time
import uuid

from veil.brain.storage.brain_read import raw_markdown

SCHEMA_ADDITIONS = (
    "ALTER TABLE memories ADD COLUMN vector_state TEXT NOT NULL DEFAULT 'ready'",
)
# P6-S6-1: derived activation/re-evaluation tables. They are intentionally kept out of the
# canonical digest (veil_brain.canonical_digest): they are recomputable state, not the memory content
# that import/verify must compare. hard_delete() still erases a memory's rows in one transaction so a
# user deletion never leaves copies of the memory behind.
TABLE_NAMES = ('tombstones', 'delete_requests', 'write_journal', 'experience_recoveries')
TABLE_DDLS = (
    'CREATE TABLE IF NOT EXISTS tombstones(memory_id TEXT PRIMARY KEY, deleted_at TEXT, reason_hash TEXT)',
    'CREATE TABLE IF NOT EXISTS delete_requests(request_id TEXT PRIMARY KEY, memory_id TEXT, reason TEXT, status TEXT, created_at TEXT, raw_json TEXT)',
    'CREATE TABLE IF NOT EXISTS write_journal(seq INTEGER PRIMARY KEY, time TEXT, operation TEXT, memory_id TEXT, detail_json TEXT, status TEXT)',
    'CREATE TABLE IF NOT EXISTS experience_recoveries(source_key TEXT PRIMARY KEY, memory_id TEXT NOT NULL, event_id TEXT NOT NULL, stage_id TEXT NOT NULL, created_at TEXT NOT NULL)',
)
SOURCES_KEPT = 20


class WriteConflict(Exception):
    """The memory changed since the caller read it; nothing was written."""


def _rolled_back(connection, exc):
    """Finish a local rollback that proves nothing in this transaction was committed.

    The write tools mark a failure as "not sent" only when this proof is present; an
    unknown result keeps the existing no-replay protection.
    """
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


def _sha(value):
    data = value.encode('utf-8') if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def memory_edit_revision(body, title, why_remembered):
    return 'v2:' + _sha(json.dumps([body or '', title or '', why_remembered or ''],
                                    ensure_ascii=False))


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def verify_trusted_digest(connection):
    from veil.brain.storage.veil_brain import digest_matches

    row = connection.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
    if not row or not digest_matches(connection, row[0]):
        raise sqlite3.DatabaseError('Brain migration does not match the trusted fingerprint')


def ensure_schema(connection):
    if getattr(connection, '_schema_ensured', False) and not connection.in_transaction:
        return
    columns = {row[1] for row in connection.execute('PRAGMA table_info(memories)')}
    need_vector_state = 'vector_state' not in columns
    present = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    missing_tables = any(name not in present for name in TABLE_NAMES)
    if not need_vector_state and not missing_tables:
        if connection.in_transaction:
            connection.commit()
        if isinstance(connection, _TrackedWrite):
            connection._schema_ensured = True
        return
    # P6-S2 review: run schema DDL and apply_digest() in ONE transaction (avoid executescript(),
    # which breaks transaction boundaries). Otherwise creating empty experience_recoveries before
    # apply_digest() leaves meta.digest stale across crashes.
    if connection.in_transaction:
        connection.commit()
    from veil.brain.storage.veil_brain import digest_matches

    connection.execute('BEGIN IMMEDIATE')
    try:
        recorded = connection.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
        trusted = not recorded or digest_matches(connection, recorded[0])
        for ddl in TABLE_DDLS:
            connection.execute(ddl)
        if not trusted:
            # Recreating an empty table can restore the exact prior fingerprint, never bless changed rows.
            verify_trusted_digest(connection)
        if need_vector_state:
            connection.execute(SCHEMA_ADDITIONS[0])
        try:
            apply_digest(connection)
        except sqlite3.Error:
            # A database without meta/canonical tables must still open for repair; the first real
            # write or import stores the digest.
            pass
        connection.commit()
        if isinstance(connection, _TrackedWrite):
            connection._schema_ensured = True
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise


class _TrackedWrite(sqlite3.Connection):
    """SQL authorization reports modified tables without rewalking untouched rows."""

    def watch(self):
        from veil.brain.storage.veil_brain import DIGEST_TABLES, table_fingerprints

        self.touched = set()
        self.fingerprints = None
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
            # The authorizer runs as SQLite compiles the statement, before changing rows.
            # Require the write transaction to exist first: it pins the checked snapshot.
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
    """Open the authority DB, validating a legacy digest before a format upgrade."""
    from veil.brain.storage.veil_brain import table_fingerprints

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
                    db.execute("UPDATE meta SET value=? WHERE key='digest'",
                               (json.dumps(fingerprints, sort_keys=True),))
                elif not stored:
                    raise sqlite3.DatabaseError('Brain integrity fingerprint is missing')
        db.watch()
        return db
    except BaseException:
        db.close()
        raise


def apply_digest(connection):
    """Update the canonical digest inside the caller's current transaction."""
    from veil.brain.storage.veil_brain import table_fingerprints

    if isinstance(connection, _TrackedWrite):
        if not connection.touched:
            return  # Receipt/derived-state updates do not change canonical content.
        hashes = {**connection.fingerprints, **table_fingerprints(connection, connection.touched)}
        value = json.dumps(hashes, sort_keys=True)
    else:
        value = json.dumps(table_fingerprints(connection), sort_keys=True)  # Offline maintenance establishes a full baseline.
    connection.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('digest', ?)", (value,))



def refresh_digest(connection):
    """Keep the stored whole-db digest current after an authority write.

    check_db()/the cutover snapshot compare meta.digest with the actual rows; a live authority
    database must not look "corrupt" merely because a memory was saved after the import.
    """
    apply_digest(connection)
    connection.commit()


def new_id(connection):
    for _ in range(20):
        memory_id = uuid.uuid4().hex[:12]
        if not connection.execute('SELECT 1 FROM memories WHERE id=?', (memory_id,)).fetchone():
            return memory_id
    raise RuntimeError('could not allocate a memory id')


def _split_raw_frontmatter(raw):
    """Split a card without normalizing its opening, header, or body bytes."""
    if not isinstance(raw, str):
        return None
    bom, text = ('\ufeff', raw[1:]) if raw.startswith('\ufeff') else ('', raw)
    first, newline, rest = text.partition('\n')
    if not newline or first.strip() != '---':
        return None
    lines = rest.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.strip() == '---':
            return bom, first + newline, ''.join(lines[:index]), line, ''.join(lines[index + 1:])
    return None


def card_storage(raw, body):
    parts = _split_raw_frontmatter(raw)
    if parts is not None and parts[-1] == body:
        return ''.join(parts[:-1]).encode('utf-8')
    return raw


def _with_metadata(raw, values, *, body=None):
    """Edit the stored card in one pass, preserving untouched front matter and line endings."""
    parts = _split_raw_frontmatter(raw)
    if parts is None:
        if body is None:
            return raw
        return _with_metadata(body, values)
    bom, opening, header, closing, rest = parts
    wanted = {key: ('true' if value else 'false') if key == 'pinned' else value
              for key, value in values.items() if value is not None}
    lines = header.splitlines(keepends=True)
    newline = '\r\n' if '\r\n' in (lines[0] if lines else '') else '\n'
    seen = set()
    out = []
    for line in lines:
        content = line.rstrip('\r\n')
        ending = line[len(content):]
        key = content.partition(':')[0].strip()
        if key in wanted:
            out.append('%s: %s%s' % (key, wanted[key], ending))
            seen.add(key)
        else:
            out.append(line)
    for key, value in wanted.items():
        if key not in seen:
            out.append('%s: %s%s' % (key, value, newline))
    return bom + opening + ''.join(out) + closing + (rest if body is None else body)


EMBEDDING_MODEL_META = 'embedding_model'


def _valid_vector(values):
    """A list of floats, whatever the embedding model's dimension is (P6-S1 G-A14), or None."""
    if not values:
        return None
    try:
        import array
        packed = array.array('f', list(values))
    except (TypeError, ValueError, OverflowError):
        return None
    return list(packed) if packed else None


def embedding_model_of(embedder):
    """The embedding model behind a provider object, or '' for a plain callable (tests, scripts)."""
    owner = getattr(embedder, '__self__', None)
    model = getattr(owner, 'model', None) if owner is not None else None
    return str(model).strip() if model else ''


def _meta_model(connection):
    try:
        row = connection.execute(
            'SELECT value FROM meta WHERE key=?', (EMBEDDING_MODEL_META,)).fetchone()
    except sqlite3.OperationalError:
        return ''
    return str((row[0] if row else '') or '').strip()


def _vector_compat(connection, vector, state, model):
    """(vector, state, reason): never store a vector from another embedding model.

    The stored model is recorded once in meta; when the configured model changes its vectors are
    incompatible, so the memory stays vector_state='pending' (and a diagnostic is journalled) until
    an operator reindexes instead of silently mixing two models.
    """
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
    return connection.execute('INSERT INTO write_journal(time, operation, memory_id, detail_json, status) '
                       'VALUES(?,?,?,?,?)',
                       (now(), operation, memory_id,
                        json.dumps(detail, ensure_ascii=False, sort_keys=True), status)).lastrowid


def _saved_memory(db, operation, key, body_sha, state, rejected, **updated):
    detail = {'body_sha256': body_sha, 'vector_state': state}
    if rejected:
        detail['vector_rejected'] = rejected
    _journal(db, operation, key, detail, state)
    return {'status': 'saved' if state == 'ready' else 'saved_index_pending', 'memory_id': key,
            'vector_state': state, 'vector_rejected': rejected, **updated}


def apply_create_memory(connection, record, *, vector=None, state='pending', embedder_model=''):
    """Insert a memory inside an already-open transaction (no commit/digest)."""
    body = record.get('body') or ''
    if not body.strip():
        raise ValueError('empty memory body')
    vector, state, rejected = _vector_compat(connection, vector, state, embedder_model)
    memory_id = record.get('id') or new_id(connection)
    body_sha = _sha(body)
    title = record.get('title') or ''
    created = record.get('created') or now()
    connection.execute(
        'INSERT INTO memories(id,bucket,file_rel,title,name,body,body_sha256,raw_markdown,'
        'raw_sha256,frontmatter_raw,frontmatter_json,created,last_active,type,importance,'
        'domain_json,tags_json,why_remembered,meaning,is_hidden,is_tombstone,is_deleted,'
        'pinned,extra_json,vector_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (memory_id, record.get('bucket') or 'dynamic',
         record.get('file_rel') or ('dynamic/%s.md' % memory_id), title, title, body,
         body_sha, b'', '', '', '{}', created, created,
         record.get('type') or 'dynamic', record.get('importance') or 5,
         json.dumps(record.get('domain') or [], ensure_ascii=False),
         json.dumps(record.get('tags') or [], ensure_ascii=False),
         record.get('why_remembered') or '', record.get('meaning') or '',
         int(bool(record.get('hidden'))), 0, 0,
         int(bool(record.get('pinned'))), '{}', state))
    if vector:
        _store_vector(connection, memory_id, body_sha, vector)
    return _saved_memory(connection, 'create', memory_id, body_sha, state, rejected)


def apply_update_memory(connection, memory_id, changes, *, vector=None, state=None,
                        operation_reason='', why_remembered='', archive_raw=False,
                        embedder_model='', archive_body=None, event_id=''):
    """Update a memory + archive single version inside an already-open transaction."""
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute('SELECT id,title,type,created,importance,pinned,why_remembered,meaning,body,raw_markdown,'
                         'vector_state FROM memories WHERE id=? AND is_deleted=0 AND is_tombstone=0',
                         (memory_id,)).fetchone()
    if row is None:
        raise KeyError(memory_id)
    old_body, card, old_state = row['body'], row['raw_markdown'], row['vector_state']
    changes = dict(changes)
    if changes.get('body') == old_body:
        changes.pop('body', None)
    body_changed = 'body' in changes
    body = changes.get('body', old_body) if body_changed else old_body
    if not isinstance(body, str) or not body.strip():
        raise ValueError('empty memory body')
    eff_state = (state or 'pending') if body_changed else old_state
    rejected = ''
    if body_changed:
        vector, eff_state, rejected = _vector_compat(connection, vector, eff_state, embedder_model)
    if not changes and archive_body is None:
        return {'status': 'saved' if old_state == 'ready' else 'saved_index_pending',
                'memory_id': memory_id, 'vector_state': old_state, 'changed': False}
    fields = sorted(changes)
    if archive_body is not None:
        fields.append('story')
    if event_id:
        fields.append(f'event:{event_id}')
    archived_old = (raw_markdown(row) or old_body) if archive_raw or archive_body is not None else old_body
    if archive_body is not None:
        archived_old = _with_metadata(archived_old, {}, body=archive_body)
    connection.execute('INSERT INTO versions(memory_id,time,operation_reason,why_remembered,'
                       'fields_json,old_content,old_sha256) VALUES(?,?,?,?,?,?,?)',
                       (memory_id, now(), operation_reason[:500], why_remembered[:500],
                        json.dumps(fields), archived_old, _sha(archived_old)))
    body_sha = _sha(body)
    # Empty BLOB denotes a native SQLite card. Only imported originals need format preservation.
    raw_hash = ''
    if card != b'':
        metadata = {k: changes[k] for k in ('title', 'importance', 'pinned') if k in changes}
        if isinstance(card, bytes) and not metadata:
            raw_hash = _sha(card + body.encode('utf-8'))
        else:
            raw = _with_metadata(card.decode('utf-8') if isinstance(card, bytes) else card,
                                 metadata, body=body if isinstance(card, bytes) or body_changed else None)
            card, raw_hash = card_storage(raw, body), _sha(raw)
    connection.execute('UPDATE memories SET body=?,body_sha256=?,raw_markdown=?,raw_sha256=?,'
                       'title=COALESCE(?,title),importance=COALESCE(?,importance),'
                       'pinned=COALESCE(?,pinned),why_remembered=COALESCE(?,why_remembered),'
                       'vector_state=COALESCE(?,vector_state) WHERE id=?',
                       (body, body_sha, card, raw_hash, changes.get('title'),
                        changes.get('importance'), changes.get('pinned'),
                        why_remembered or None, eff_state if body_changed else None, memory_id))
    if body_changed and eff_state == 'ready' and vector:
        _store_vector(connection, memory_id, body_sha, vector)
    elif body_changed:
        connection.execute('DELETE FROM vectors WHERE memory_id=?', (memory_id,))
    return _saved_memory(connection, 'update', memory_id, body_sha, eff_state, rejected,
                         changed=True, body_changed=body_changed)


def _store_vector(connection, memory_id, body_sha, values):
    import array
    blob = array.array('f', values).tobytes()
    connection.execute('INSERT OR REPLACE INTO vectors(memory_id,dim,vector,vector_sha256,'
                       'updated_at,content_hash) VALUES(?,?,?,?,?,?)',
                       (memory_id, len(values), blob, _sha(blob), now(), body_sha))


def _check_expected_sha(connection, memory_id, expected_sha256, *, story=None, require_full=False):
    if not expected_sha256 and not require_full:
        return
    row = connection.execute(
        'SELECT body, body_sha256, title, why_remembered FROM memories WHERE id=?',
        (memory_id,)).fetchone()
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
    if not db.execute("SELECT 1 FROM memories WHERE id=? AND NOT is_deleted AND NOT is_tombstone",
                      (key,)).fetchone():
        raise KeyError(key)
    bucket, kind = ('archive', 'archived') if archived else ('dynamic', 'dynamic')
    if not archived:
        db.execute('UPDATE memories SET is_deleted=0,deleted_at=NULL WHERE id=?', (key,))
        _sidecar(db, key, 'restored')
    db.execute('UPDATE memories SET bucket=?,type=? WHERE id=?', (bucket, kind, key))
    _sidecar(db, key, 'archived' if archived else 'unarchived')
    if not archived:
        db.execute('UPDATE sidecar_state SET merged_into=NULL WHERE memory_id=?', (key,))
    _journal(db, 'state', key, {'archived': archived, 'deleted': None if archived else False,
                                'reason_hash': _sha(reason)[:16]}, 'saved')


def _sidecar(db, memory_id, kind, raw=None, *, when=None, target=None, via=None):
    db.execute('INSERT INTO sidecar_events(memory_id,kind,time,to_id,via,raw_json) VALUES(?,?,?,?,?,?)',
               (memory_id, kind, when or now(), target, via,
                json.dumps({'memory_id': memory_id, 'kind': kind} if raw is None else raw,
                           ensure_ascii=False, sort_keys=True)))


def _store_state(db, memory_id, **fields):
    row = {'links_json': '[]', 'sources_json': '[]', **fields}
    db.execute(f"INSERT INTO sidecar_state(memory_id,{','.join(row)}) "
               f"VALUES({','.join('?' for _ in range(len(row) + 1))}) ON CONFLICT(memory_id) DO UPDATE SET "
               + ','.join(f'{col}=excluded.{col}' for col in fields), (memory_id, *row.values()))


def save_sidecar(connection, row):
    with _write_tx(connection):
        if row.get('kind') in ('link','unlink'):
            migrate_continuations(connection)
        apply_sidecar(connection, row)


def apply_sidecar(db, row):
    kind, key, when = row.get('kind'), row.get('memory_id'), row.get('time') or now()
    target = row.get('to')
    if not isinstance(target, str):
        target = row.get('merged_into')
        if not isinstance(target, str):
            target = None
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
    request = dict(row)
    request.setdefault('created_at', now())
    with _write_tx(connection):
        connection.execute(
            'INSERT INTO delete_requests(request_id,memory_id,reason,status,created_at,raw_json) '
            'VALUES(?,?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET status=excluded.status, '
            'raw_json=excluded.raw_json',
            (request['request_id'], request.get('memory_id'), request.get('reason'),
             request['status'], request['created_at'], json.dumps(request, ensure_ascii=False)))


def confirm_delete_pending(connection, memory_id):
    # Under the role lock, never recreate a pending request for an erased card.
    request_id = 'confirmed:' + memory_id
    if connection.execute('SELECT 1 FROM tombstones WHERE memory_id=?', (memory_id,)).fetchone():
        with _write_tx(connection):
            connection.execute('DELETE FROM delete_requests WHERE request_id=?', (request_id,))
        return False
    save_delete_request(connection, {'request_id': request_id, 'memory_id': memory_id, 'status': 'pending'})
    return True


def _erase_memory(connection, memory_id, tables):
    # P6-S6-1: activation/proposal rows are derived state about this memory; a user deletion
    # must erase them in the same transaction rather than leave a behavioural trace behind.
    for table in ('vectors', 'versions', 'relations', 'sources', 'quotes', 'sidecar_state',
                  'sidecar_events', 'experience_recoveries', 'memory_activation',
                  'memory_delivery_events', 'memory_delivery_receipts',
                  'memory_importance_proposals'):
        if table in tables:
            connection.execute('DELETE FROM %s WHERE memory_id=?' % table, (memory_id,))
    if 'relations' in tables:
        connection.execute("DELETE FROM relations WHERE type='continuation' AND target_id=?", (memory_id,))
    if 'delete_requests' in tables:
        # Keep the request marker (a pending delete must not look resolved) but never the text
        # Lan typed as the reason.
        for request_id, status, created_at in connection.execute(
                'SELECT request_id,status,created_at FROM delete_requests WHERE memory_id=?',
                (memory_id,)).fetchall():
            connection.execute(
                'UPDATE delete_requests SET reason=?,raw_json=? WHERE request_id=?',
                ('', json.dumps({'request_id': request_id, 'memory_id': memory_id,
                                 'reason': '', 'status': status, 'created_at': created_at},
                                ensure_ascii=False, sort_keys=True), request_id))
    if 'event_ledger' in tables:
        # Evidence follows its surviving stage; an orphan follows its recorded owner.
        owned = (" AND (kind!='stage-evidence' OR NOT EXISTS (SELECT 1 FROM event_stages s "
                 "WHERE s.stage_id=event_ledger.stage_id))") if 'event_stages' in tables else ''
        connection.execute("DELETE FROM event_ledger WHERE memory_id=?" + owned, (memory_id,))
    if 'event_sources' in tables:
        affected = [row[0] for row in connection.execute(
            'SELECT DISTINCT event_id FROM event_sources WHERE memory_id=?', (memory_id,))]
        if 'events' in tables:
            affected = sorted(set(affected) | {row[0] for row in connection.execute(
                'SELECT event_id FROM events WHERE memory_id=?', (memory_id,))})
        connection.execute('DELETE FROM event_sources WHERE memory_id=?', (memory_id,))
        if 'events' in tables:
            connection.execute('UPDATE events SET memory_id=NULL WHERE memory_id=?', (memory_id,))
        for event_id in affected:
            remaining = connection.execute(
                'SELECT COUNT(*) FROM event_sources WHERE event_id=?', (event_id,)).fetchone()[0]
            if remaining:
                continue
            if 'event_ledger' in tables:
                connection.execute("DELETE FROM event_ledger WHERE event_id=?" + owned, (event_id,))
                if 'event_stages' in tables:
                    connection.execute("DELETE FROM event_ledger WHERE kind='stage-evidence' AND stage_id IN "
                                       "(SELECT stage_id FROM event_stages WHERE event_id=?)", (event_id,))
            if 'event_stages' in tables:
                connection.execute('DELETE FROM event_stages WHERE event_id=?', (event_id,))
            if 'events' in tables:
                connection.execute('DELETE FROM events WHERE event_id=?', (event_id,))
    elif 'events' in tables:
        # Older Brain schemas have the event table but no source table.
        connection.execute('DELETE FROM events WHERE memory_id=?', (memory_id,))
    connection.execute('DELETE FROM memories WHERE id=?', (memory_id,))


def _purge_library_postings(db, tables):
    # A portable FTS5 delete initially leaves old terms in segments. Full merge
    # drops those sectors before the confirmed deletion or restored copy can commit.
    for index in ('library_memories','library_events','library_event_stages'):
        if index in tables:
            db.execute(f"INSERT INTO {index}({index}) VALUES('optimize')")


def apply_restore_tombstones(connection, markers):
    """Apply original deletion markers to a staged, offline database in one write."""
    ensure_schema(connection)
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    connection.execute('PRAGMA secure_delete=ON')
    with _write_tx(connection):
        for memory_id, deleted_at, reason_hash in markers:
            _erase_memory(connection, memory_id, tables)
            connection.execute(
                'INSERT OR IGNORE INTO tombstones(memory_id,deleted_at,reason_hash) VALUES(?,?,?)',
                (memory_id, deleted_at, reason_hash))
        _purge_library_postings(connection, tables)


def hard_delete(connection, memory_id, reason=''):
    """Erase sensitive content, keep only the minimal marker that prevents resurrection."""
    ensure_schema(connection)
    if not connection.execute('SELECT 1 FROM memories WHERE id=?', (memory_id,)).fetchone():
        # A confirmed legacy deletion may have only drafts left, with no card row.
        with _write_tx(connection):
            connection.execute('DELETE FROM delete_requests WHERE request_id=?', ('confirmed:' + memory_id,))
        return {'status': 'missing', 'memory_id': memory_id}
    reason_hash = _sha(reason)[:16]
    connection.execute('PRAGMA secure_delete=ON')
    with _write_tx(connection):
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        _erase_memory(connection, memory_id, tables)
        _purge_library_postings(connection, tables)
        connection.execute('INSERT OR REPLACE INTO tombstones(memory_id,deleted_at,reason_hash) '
                           'VALUES(?,?,?)', (memory_id, now(), reason_hash))
        connection.execute("DELETE FROM delete_requests WHERE request_id=?", ('confirmed:' + memory_id,))
        _journal(connection, 'hard_delete', memory_id, {'reason_hash': reason_hash}, 'saved')
    return {'status': 'saved', 'memory_id': memory_id, 'tombstone': True}


def apply_merge_into(connection, source_id, target_id, reason=''):
    """Archive a duplicate within the caller's transaction."""
    if source_id == target_id:
        raise ValueError('cannot merge a memory into itself')
    if not connection.execute('SELECT 1 FROM memories WHERE id=?', (target_id,)).fetchone():
        raise KeyError(target_id)
    if not connection.execute("UPDATE memories SET bucket='archive',type='archived' WHERE id=? "
                              "AND is_deleted=0 AND is_tombstone=0", (source_id,)).rowcount:
        raise KeyError(source_id)
    _store_state(connection, source_id, merged_into=target_id)
    _sidecar(connection, source_id, 'merged_into', {'memory_id': source_id, 'kind': 'merged_into',
                                                     'to': target_id, 'reason_hash': _sha(reason)[:16]})
    _journal(connection, 'merge', source_id, {'target': target_id}, 'saved')


def retry_pending_vectors(connection, embedder, *, model='', after=0):
    ensure_schema(connection)
    # A foreground write is not a full reindex: one new vector plus at most eleven repairs.
    pending = "vector_state='pending' AND is_deleted=0 AND is_tombstone=0"
    total = connection.execute(f'SELECT count(*) FROM memories WHERE {pending}').fetchone()[0]
    saved = 0
    model = str(model or '').strip() or embedding_model_of(embedder)
    stored_model = _meta_model(connection)
    if total and stored_model and model and stored_model != model:
        # P6-S1 post-merge review: after an embedding-model switch the stored vectors (and the
        # recorded model) are incompatible. Embedding every pending body before the compatibility
        # check would pay for vectors that can never be stored, on every retry, forever. Wait for
        # the explicit operator reindex instead; no request, no write, no lock held.
        return {'retried': 0, 'saved': 0, 'pending': total, 'cursor': after,
                'blocked': 'embedding_model_mismatch',
                'stored_model': stored_model, 'current_model': model}
    # Advance past the last attempt, wrapping at the tail, so a broken row never
    # monopolizes the bounded batch. This is just a scan cursor, not persisted state.
    query = f'SELECT rowid,id,body FROM memories WHERE {pending} AND rowid>? ORDER BY rowid LIMIT 11'
    rows = connection.execute(query, (after,)).fetchall()
    if not rows and after:
        rows = connection.execute(query, (0,)).fetchall()
    retried = 0
    for after, memory_id, body in rows:
        retried += 1
        try:
            values = _valid_vector(embedder(body))
        except (TypeError, ValueError):
            continue
        except Exception as exc:
            if getattr(exc, 'status_code', None) in (400, 413, 422):
                continue  # The provider can reject just this input.
            break  # No remaining budget, connection, credentials, or available provider.
        if not values:
            continue
        try:
            with connection:
                connection.execute('BEGIN IMMEDIATE')
                if not connection.execute("SELECT 1 FROM memories WHERE id=? AND body=? AND "
                                          "vector_state='pending' AND NOT is_deleted AND NOT is_tombstone",
                                          (memory_id, body)).fetchone():
                    continue
                values, _, _ = _vector_compat(connection, values, 'ready', model)
                if not values:
                    continue
                _store_vector(connection, memory_id, _sha(body), values)
                connection.execute("UPDATE memories SET vector_state='ready' WHERE id=?", (memory_id,))
                apply_digest(connection)
        except Exception:
            break
        saved += 1
    return {'retried': retried, 'saved': saved, 'pending': total - saved, 'cursor': after}


def prepare_embedding_reindex(connection, model):
    """Explicit operator step after deliberately changing the embedding model.

    Every stored vector belongs to the old model. This clears them, marks the live memories
    vector_state='pending' (so retry_pending_vectors re-embeds them with the new model) and removes
    the recorded model identity, in ONE transaction with a journal row and a fresh digest. It is
    never called automatically: switching models is an operator decision, and silently re-embedding
    the whole library would be a paid action nobody asked for.
    """
    ensure_schema(connection)
    model = str(model or '').strip()
    if not model:
        raise ValueError('the new embedding model name is required')
    live = connection.execute(
        "SELECT COUNT(*) FROM memories WHERE is_deleted=0 AND is_tombstone=0").fetchone()[0]
    with _write_tx(connection):
        cleared = connection.execute('SELECT COUNT(*) FROM vectors').fetchone()[0]
        connection.execute('DELETE FROM vectors')
        connection.execute("UPDATE memories SET vector_state='pending' "
                           "WHERE is_deleted=0 AND is_tombstone=0")
        try:
            connection.execute("DELETE FROM meta WHERE key=?", (EMBEDDING_MODEL_META,))
        except sqlite3.OperationalError:
            pass
        detail = {'model': model, 'vectors_cleared': int(cleared),
                  'memories_marked_pending': int(live)}
        _journal(connection, 'reindex-vectors', '', detail, 'saved')
    return {'model': model, 'vectors_cleared': int(cleared),
            'memories_marked_pending': int(live)}


def _state_list(db, key, field):
    row = db.execute(f'SELECT {field} FROM sidecar_state WHERE memory_id=?', (key,)).fetchone()
    try:
        return json.loads(row[0]) if row and row[0] else []
    except ValueError:
        return []


def add_source(connection, memory_id, via, when=None):
    sources = _state_list(connection, memory_id, 'sources_json')
    sources = [*sources, {'time': when or now(), 'via': via}][-SOURCES_KEPT:]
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
    args = (memory_id, target_id)
    where = " WHERE memory_id=? AND target_id=? AND type='continuation'"
    if present:
        connection.execute("INSERT OR IGNORE INTO sidecar_state(memory_id,links_json,sources_json) VALUES(?,'[]','[]')", (memory_id,))
        connection.execute("INSERT INTO relations(memory_id,ord,target_id,type) "
                           "SELECT ?,coalesce((SELECT max(ord)+1 FROM relations WHERE memory_id=?),0),?,'continuation' "
                           "WHERE NOT EXISTS (SELECT 1 FROM relations" + where + ")", (memory_id,memory_id,target_id,*args))
        _sidecar(connection, memory_id, 'link', {'memory_id': memory_id, 'kind': 'link', 'to': target_id})
    else:
        connection.execute("DELETE FROM relations" + where, args)
