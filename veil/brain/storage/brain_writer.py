"""P2-A: transactional Brain writes. Brain is the authority; no Ombre is called here.

Three outcomes are explicit: saved (memory, version/state, vector and journal committed),
saved_index_pending (memory committed, embedding failed and retried later) and failed (nothing
committed). A hard delete keeps only a minimal tombstone, never the body or quotes.
"""
from __future__ import annotations

from pathlib import Path
import hashlib
import json
import sqlite3
import time
import uuid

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
TABLES = ';\n'.join(TABLE_DDLS) + ';\n'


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


def _sha(value):
    data = value.encode('utf-8') if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def memory_edit_revision(body, title, why_remembered):
    return 'v2:' + _sha(json.dumps([body or '', title or '', why_remembered or ''],
                                    ensure_ascii=False))


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def ensure_schema(connection):
    columns = {row[1] for row in connection.execute('PRAGMA table_info(memories)')}
    need_vector_state = 'vector_state' not in columns
    present = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    missing_tables = any(name not in present for name in TABLE_NAMES)
    if not need_vector_state and not missing_tables:
        if connection.in_transaction:
            connection.commit()
        return
    # P6-S2 review: run schema DDL and apply_digest() in ONE transaction (avoid executescript(),
    # which breaks transaction boundaries). Otherwise creating empty experience_recoveries before
    # apply_digest() leaves meta.digest stale across crashes.
    if connection.in_transaction:
        connection.commit()
    connection.execute('BEGIN IMMEDIATE')
    try:
        if need_vector_state:
            connection.execute(SCHEMA_ADDITIONS[0])
        for ddl in TABLE_DDLS:
            connection.execute(ddl)
        try:
            apply_digest(connection)
        except sqlite3.Error:
            # A database without meta/canonical tables must still open for repair; the first real
            # write or import stores the digest.
            pass
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise


class _TrackedWrite(sqlite3.Connection):
    """SQL authorization reports modified tables without rewalking untouched rows."""

    def watch(self):
        from veil.brain.storage.veil_brain import DIGEST_TABLES, table_fingerprints

        self.touched = set()
        tables = set(DIGEST_TABLES)

        def capture(action, table, arg, database, _origin):
            if action == sqlite3.SQLITE_TRANSACTION:
                self.touched.clear()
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
            recorded = json.loads(self.execute("SELECT value FROM meta WHERE key='digest'").fetchone()[0])
            actual = table_fingerprints(self, (table,))
            if not recorded or recorded.get(table) != actual[table]:
                return sqlite3.SQLITE_DENY
            self.touched.add(table)
            return sqlite3.SQLITE_OK

        self.set_authorizer(capture)


def connect_write(path, *, timeout=30):
    """Open the authority DB, validating a legacy digest before a format upgrade."""
    from veil.brain.storage.veil_brain import canonical_digest, table_fingerprints

    db = sqlite3.connect(path, timeout=timeout, factory=_TrackedWrite, cached_statements=0)
    try:
        row = db.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
        if not row or not row[0].startswith('{'):
            with db:
                db.execute('BEGIN IMMEDIATE')
                current = db.execute("SELECT value FROM meta WHERE key='digest'").fetchone()
                stored = current[0] if current else None
                if stored and not stored.startswith('{'):
                    if stored != canonical_digest(db):
                        raise sqlite3.DatabaseError('Brain integrity fingerprint does not match the legacy baseline')
                    db.execute("UPDATE meta SET value=? WHERE key='digest'",
                               (json.dumps(table_fingerprints(db), sort_keys=True),))
                elif not stored:
                    raise sqlite3.DatabaseError('Brain integrity fingerprint is missing')
        db.watch()
        return db
    except BaseException:
        db.close()
        raise


def apply_digest(connection):
    """Update the canonical digest inside the caller's current transaction."""
    from veil.brain.storage.veil_brain import DIGEST_TABLES, canonical_digest, table_fingerprints

    if isinstance(connection, _TrackedWrite):
        stored = connection.execute("SELECT value FROM meta WHERE key='digest'").fetchone()[0]
        hashes = json.loads(stored)
        hashes.update(table_fingerprints(connection, connection.touched.intersection(DIGEST_TABLES)))
        value = json.dumps(hashes, sort_keys=True)
    else:
        # Explicit offline maintenance/legacy fixtures still establish a full baseline.
        value = canonical_digest(connection)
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


def _frontmatter(record):
    lines = ['---', 'id: %s' % record['id']]
    for key in ('title', 'type', 'created', 'importance'):
        if record.get(key) not in (None, ''):
            lines.append('%s: %s' % (key, record[key]))
    if record.get('pinned'):
        lines.append('pinned: true')
    if record.get('why_remembered'):
        lines.append('why_remembered: %s' % record['why_remembered'])
    lines.append('---')
    return '\n'.join(lines) + '\n'


def _split_raw_frontmatter(raw):
    """(bom, opening line, header, closing line, rest) of a Markdown memory, or None.

    P6-S1 G-A04: the old code only accepted LF; the 154 CRLF memories silently skipped metadata
    sync. Line endings are preserved exactly, so updating one field never rewrites the whole file."""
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


def _with_metadata(raw, values):
    """Keep raw_markdown's front matter in step with title/importance/pinned.
    Recall and the memory page read these fields; a database-only update would leave them stale.
    LF, CRLF and a UTF-8 BOM are all accepted; every untouched line and the body stay byte-identical."""
    parts = _split_raw_frontmatter(raw)
    if parts is None:
        return raw
    bom, opening, header, closing, rest = parts
    wanted = {key: value for key, value in values.items() if value is not None}
    lines = header.splitlines(keepends=True)
    newline = '\r\n' if '\r\n' in (lines[0] if lines else '') else '\n'
    seen = set()
    out = []
    for line in lines:
        content = line.rstrip('\r\n')
        ending = line[len(content):]
        key = content.partition(':')[0].strip()
        if key in wanted:
            value = wanted[key]
            if key == 'pinned':
                value = 'true' if value else 'false'
            out.append('%s: %s%s' % (key, value, ending))
            seen.add(key)
        else:
            out.append(line)
    for key, value in wanted.items():
        if key not in seen:
            if key == 'pinned':
                value = 'true' if value else 'false'
            out.append('%s: %s%s' % (key, value, newline))
    return bom + opening + ''.join(out) + closing + rest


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


def _remember_embedding_model(connection, model):
    if not model:
        return
    if _meta_model(connection):
        return
    try:
        connection.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                           (EMBEDDING_MODEL_META, model))
    except sqlite3.OperationalError:
        pass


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
    _remember_embedding_model(connection, model)
    return vector, state, ''


def _vector(record, vector, embedder):
    if vector is not None:
        values = _valid_vector(vector)
        return (values, 'ready') if values else (None, 'pending')
    if embedder is None:
        return None, 'pending'
    try:
        values = _valid_vector(embedder(record['body']))
    except Exception:
        values = None
    return (values, 'ready') if values else (None, 'pending')


def _journal(connection, operation, memory_id, detail, status):
    connection.execute('INSERT INTO write_journal(time, operation, memory_id, detail_json, status) '
                       'VALUES(?,?,?,?,?)',
                       (now(), operation, memory_id,
                        json.dumps(detail, ensure_ascii=False, sort_keys=True), status))


def _prepare_memory_vector(body, vector, embedder):
    return _vector({'body': body}, vector, embedder)


def apply_create_memory(connection, record, *, vector=None, state='pending', embedder_model='',
                        operation_id=None):
    """Insert a memory inside an already-open transaction (no commit/digest)."""
    body = record.get('body') or ''
    if not body.strip():
        raise ValueError('empty memory body')
    vector, state, rejected = _vector_compat(connection, vector, state, embedder_model)
    memory_id = record.get('id') or new_id(connection)
    title = record.get('title') or ''
    created = record.get('created') or now()
    frontmatter = _frontmatter({'id': memory_id, 'title': title,
                                'type': record.get('type') or 'dynamic',
                                'created': created, 'importance': record.get('importance'),
                                'pinned': record.get('pinned'),
                                'why_remembered': record.get('why_remembered')})
    raw = frontmatter + body
    connection.execute(
        'INSERT INTO memories(id,bucket,file_rel,title,name,body,body_sha256,raw_markdown,'
        'raw_sha256,frontmatter_raw,frontmatter_json,created,last_active,type,importance,'
        'domain_json,tags_json,why_remembered,meaning,is_hidden,is_tombstone,is_deleted,'
        'pinned,extra_json,vector_state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (memory_id, record.get('bucket') or 'dynamic',
         record.get('file_rel') or ('dynamic/%s.md' % memory_id), title, title, body,
         _sha(body), raw, _sha(raw), '', '{}', created, created,
         record.get('type') or 'dynamic', record.get('importance') or 5,
         json.dumps(record.get('domain') or [], ensure_ascii=False),
         json.dumps(record.get('tags') or [], ensure_ascii=False),
         record.get('why_remembered') or '', record.get('meaning') or '',
         int(bool(record.get('hidden'))), 0, 0,
         int(bool(record.get('pinned'))), '{}', state))
    if vector:
        blob = _vector_blob(vector)
        connection.execute(
            'INSERT OR REPLACE INTO vectors(memory_id,dim,vector,vector_sha256,updated_at,content_hash) '
            'VALUES(?,?,?,?,?,?)',
            (memory_id, len(vector), blob, _sha(blob), now(), _sha(body)))
    detail = {'body_sha256': _sha(body), 'vector_state': state}
    if rejected:
        detail['vector_rejected'] = rejected
    if operation_id:
        detail['operation_id'] = operation_id
    _journal(connection, 'create', memory_id, detail, state)
    return {'status': 'saved' if state == 'ready' else 'saved_index_pending',
            'memory_id': memory_id, 'vector_state': state, 'vector_rejected': rejected}


def apply_update_memory(connection, memory_id, changes, *, vector=None, state=None,
                        operation_reason='', why_remembered='', archive_raw=False,
                        embedder_model='', operation_id=None):
    """Update a memory + archive single version inside an already-open transaction."""
    row = connection.execute('SELECT body,raw_markdown,file_rel,vector_state FROM memories WHERE id=? AND '
                             'is_deleted=0 AND is_tombstone=0', (memory_id,)).fetchone()
    if row is None:
        raise KeyError(memory_id)
    old_body, old_raw, file_rel, old_state = row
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
    if not changes:
        return {'status': 'saved' if old_state == 'ready' else 'saved_index_pending',
                'memory_id': memory_id, 'vector_state': old_state, 'changed': False}
    fields = sorted(changes)
    archived_old = old_raw if (archive_raw and isinstance(old_raw, str) and old_raw) else old_body
    connection.execute('INSERT INTO versions(memory_id,time,operation_reason,why_remembered,'
                       'fields_json,old_content,old_sha256) VALUES(?,?,?,?,?,?,?)',
                       (memory_id, now(), operation_reason[:500], why_remembered[:500],
                        json.dumps(fields), archived_old, _sha(archived_old)))
    parts = _split_raw_frontmatter(old_raw)
    if 'raw_markdown' in changes:
        raw = changes['raw_markdown']
    elif parts is not None:
        # Replace only the body, and only when it changed. The front matter can repeat the body's
        # words in a title or why_remembered field, where str.replace(..., 1) would rewrite it.
        bom, opening, header, closing, rest = parts
        raw = bom + opening + header + closing + (body if body_changed else rest)
    else:
        raw = body if body_changed else old_raw
    raw = _with_metadata(raw, {'title': changes.get('title'),
                               'importance': changes.get('importance'),
                               'pinned': changes.get('pinned')})
    connection.execute('UPDATE memories SET body=?,body_sha256=?,raw_markdown=?,raw_sha256=?,'
                       'title=COALESCE(?,title),importance=COALESCE(?,importance),'
                       'pinned=COALESCE(?,pinned),why_remembered=COALESCE(?,why_remembered),'
                       'vector_state=COALESCE(?,vector_state) WHERE id=?',
                       (body, _sha(body), raw, _sha(raw), changes.get('title'),
                        changes.get('importance'), changes.get('pinned'),
                        why_remembered or None, eff_state if body_changed else None, memory_id))
    if body_changed and eff_state == 'ready' and vector:
        blob = _vector_blob(vector)
        connection.execute('INSERT OR REPLACE INTO vectors(memory_id,dim,vector,vector_sha256,'
                           'updated_at,content_hash) VALUES(?,?,?,?,?,?)',
                           (memory_id, len(vector), blob, _sha(blob), now(), _sha(body)))
    elif body_changed:
        connection.execute('DELETE FROM vectors WHERE memory_id=?', (memory_id,))
    detail = {'body_sha256': _sha(body), 'vector_state': eff_state}
    if rejected:
        detail['vector_rejected'] = rejected
    if operation_id:
        detail['operation_id'] = operation_id
    _journal(connection, 'update', memory_id, detail, eff_state)
    return {'status': 'saved' if eff_state == 'ready' else 'saved_index_pending',
            'memory_id': memory_id, 'vector_state': eff_state, 'changed': True,
            'vector_rejected': rejected, 'body_changed': body_changed}


def create_memory(connection, record, *, vector=None, embedder=None, operation_id=None):
    """Insert one memory. Returns saved or saved_index_pending; raises on a DB failure."""
    ensure_schema(connection)
    body = record.get('body') or ''
    if not body.strip():
        raise ValueError('empty memory body')
    vector, state = _vector({**record, 'body': body}, vector, embedder)
    model = embedding_model_of(embedder)
    try:
        connection.execute('BEGIN IMMEDIATE')
        result = apply_create_memory(connection, record, vector=vector, state=state,
                                     embedder_model=model, operation_id=operation_id)
        apply_digest(connection)
        connection.commit()
    except Exception as exc:
        _rolled_back(connection, exc)
        raise
    return result


def _vector_blob(values):
    import array
    return array.array('f', values).tobytes()


def update_memory(connection, memory_id, changes, *, vector=None, embedder=None,
                  operation_reason='', why_remembered='', archive_raw=False,
                  expected_sha256='', operation_id=None):
    """Rewrite a memory, archiving the old version first, in one transaction.

    When ``expected_sha256`` is given, it is compared inside the same BEGIN IMMEDIATE
    transaction that writes, so a background update can never slip between check and write.
    """
    ensure_schema(connection)
    body_changed = 'body' in changes
    body = changes.get('body') if body_changed else None
    if body_changed and (not isinstance(body, str) or not body.strip()):
        raise ValueError('empty memory body')
    if body_changed:
        vector, state = _vector({'body': body}, vector, embedder)
    else:
        vector, state = None, None
    model = embedding_model_of(embedder)
    try:
        connection.execute('BEGIN IMMEDIATE')
        if expected_sha256:
            row = connection.execute(
                'SELECT body, body_sha256, title, why_remembered FROM memories WHERE id=?',
                (memory_id,)).fetchone()
            current = None
            if row is not None:
                current = (memory_edit_revision(row[0], row[2], row[3])
                           if expected_sha256.startswith('v2:') else (row[1] or _sha(row[0] or '')))
            if current != expected_sha256:
                raise WriteConflict(memory_id)
        result = apply_update_memory(
            connection, memory_id, changes, vector=vector, state=state,
            operation_reason=operation_reason, why_remembered=why_remembered,
            archive_raw=archive_raw, embedder_model=model, operation_id=operation_id)
        apply_digest(connection)
        connection.commit()
    except Exception as exc:
        _rolled_back(connection, exc)
        raise
    return result


def set_state(connection, memory_id, *, locked=None, archived=None, deleted=None,
              reason=''):
    """State changes keep the existing visibility contract; no blanket 'unsearchable'."""
    ensure_schema(connection)
    row = connection.execute('SELECT is_deleted,is_tombstone FROM memories WHERE id=?',
                             (memory_id,)).fetchone()
    if row is None or row[0] or row[1]:
        raise KeyError(memory_id)
    try:
        connection.execute('BEGIN IMMEDIATE')
        if deleted is not None:
            connection.execute('UPDATE memories SET is_deleted=?,deleted_at=? WHERE id=?',
                               (int(bool(deleted)), now() if deleted else None, memory_id))
            _sidecar(connection, memory_id, 'deleted' if deleted else 'restored')
        if archived is not None:
            connection.execute("UPDATE memories SET bucket=?,type=? WHERE id=?",
                               ('archive' if archived else 'dynamic',
                                'archived' if archived else 'dynamic', memory_id))
            _sidecar(connection, memory_id, 'archived' if archived else 'unarchived')
            if not archived:
                # Un-archiving ends the merge relationship; the folded log and the read paths must
                # agree that this memory is no longer merged into another one.
                connection.execute('UPDATE sidecar_state SET merged_into=NULL WHERE memory_id=?',
                                   (memory_id,))
        if locked is not None:
            connection.execute(
                "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json) VALUES(?,?, '[]','[]') "
                'ON CONFLICT(memory_id) DO UPDATE SET locked=excluded.locked',
                (memory_id, int(bool(locked))))
            _sidecar(connection, memory_id, 'locked' if locked else 'unlocked', raw={'locked': bool(locked)})
        _journal(connection, 'state', memory_id, {'locked': locked,
                                                   'archived': archived, 'deleted': deleted,
                                                   'reason_hash': _sha(reason)[:16]}, 'saved')
        apply_digest(connection)
        connection.commit()
    except Exception as exc:
        _rolled_back(connection, exc)
        raise
    return {'status': 'saved', 'memory_id': memory_id}


def _sidecar(connection, memory_id, kind, raw=None):
    payload = {'memory_id': memory_id, 'kind': kind}
    if isinstance(raw, dict):
        payload.update(raw)
    connection.execute('INSERT INTO sidecar_events(memory_id,kind,time,raw_json) VALUES(?,?,?,?)',
                       (memory_id, kind, now(),
                        json.dumps(payload, ensure_ascii=False, sort_keys=True)))


def save_sidecar(connection, row):
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        kind = row.get('kind')
        memory_id = row.get('memory_id')
        when = row.get('time') or now()
        target = row.get('to')
        if not isinstance(target, str):
            # Historical merge rows named the target 'merged_into' instead of 'to'.
            target = row.get('merged_into') if isinstance(row.get('merged_into'), str) else None
        if kind not in ('link',):
            connection.execute('INSERT INTO sidecar_events(memory_id,kind,time,to_id,via,raw_json) '
                               'VALUES(?,?,?,?,?,?)',
                               (memory_id, kind, when, target, row.get('via'),
                                json.dumps(row, ensure_ascii=False, sort_keys=True)))
        # Keep sidecar_state in step with every folded field, so the Brain read paths
        # (brain_read/p4/health) see the same answer as Sidecar.all().
        if kind in ('lock', 'locked', 'unlock', 'unlocked'):
            locked = 1 if kind in ('lock', 'locked') else 0
            connection.execute(
                "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json) VALUES(?,?, '[]','[]') "
                'ON CONFLICT(memory_id) DO UPDATE SET locked=excluded.locked', (memory_id, locked))
        elif kind in ('link', 'unlink') and isinstance(row.get('to'), str):
            _set_link(connection, memory_id, row['to'], present=kind == 'link')
        elif kind == 'lan_edit':
            connection.execute(
                "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,lan_edited,"
                "peter_after_lan) VALUES(?,0,'[]','[]',?,NULL) ON CONFLICT(memory_id) DO UPDATE SET "
                'lan_edited=excluded.lan_edited, peter_after_lan=NULL', (memory_id, when))
        elif kind in ('peter_after_lan', 'seen'):
            value = when if kind == 'peter_after_lan' else None
            connection.execute(
                "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,peter_after_lan) "
                "VALUES(?,0,'[]','[]',?) ON CONFLICT(memory_id) DO UPDATE SET "
                'peter_after_lan=excluded.peter_after_lan', (memory_id, value))
        elif kind == 'source' and isinstance(row.get('via'), str):
            add_source(connection, memory_id, row['via'], when)
        elif kind in ('merged', 'merged_into') and target:
            connection.execute(
                "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,merged_into) "
                "VALUES(?,0,'[]','[]',?) ON CONFLICT(memory_id) DO UPDATE SET merged_into=excluded.merged_into",
                (memory_id, target))
        elif kind == 'unarchived':
            connection.execute('UPDATE sidecar_state SET merged_into=NULL WHERE memory_id=?',
                               (memory_id,))
        apply_digest(connection)


def save_delete_request(connection, row):
    request = dict(row)
    request.setdefault('created_at', now())
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        connection.execute(
            'INSERT INTO delete_requests(request_id,memory_id,reason,status,created_at,raw_json) '
            'VALUES(?,?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET status=excluded.status, '
            'raw_json=excluded.raw_json',
            (request['request_id'], request.get('memory_id'), request.get('reason'),
             request['status'], request['created_at'], json.dumps(request, ensure_ascii=False)))
        apply_digest(connection)


def _erase_memory(connection, memory_id, tables):
    # P6-S6-1: activation/proposal rows are derived state about this memory; a user deletion
    # must erase them in the same transaction rather than leave a behavioural trace behind.
    for table in ('vectors', 'versions', 'relations', 'sources', 'quotes', 'sidecar_state',
                  'sidecar_events', 'experience_recoveries', 'memory_activation',
                  'memory_delivery_events', 'memory_delivery_receipts',
                  'memory_importance_proposals'):
        if table in tables:
            connection.execute('DELETE FROM %s WHERE memory_id=?' % table, (memory_id,))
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
        # Event-lifecycle rows carry stage text; this memory's rows go with it.
        connection.execute('DELETE FROM event_ledger WHERE memory_id=?', (memory_id,))
    if 'event_sources' in tables:
        affected = [row[0] for row in connection.execute(
            'SELECT DISTINCT event_id FROM event_sources WHERE memory_id=?', (memory_id,))]
        if 'events' in tables:
            affected = sorted(set(affected) | {row[0] for row in connection.execute(
                'SELECT event_id FROM events WHERE memory_id=?', (memory_id,))})
        connection.execute('DELETE FROM event_sources WHERE memory_id=?', (memory_id,))
        if 'events' in tables:
            connection.execute('UPDATE events SET memory_id=NULL WHERE memory_id=?', (memory_id,))
            if affected:
                marks = ','.join('?' * len(affected))
                connection.execute(
                    'UPDATE events SET source_count=(SELECT COUNT(*) FROM event_sources '
                    'WHERE event_sources.event_id=events.event_id) WHERE event_id IN (%s)' % marks,
                    affected)
        for event_id in affected:
            remaining = connection.execute(
                'SELECT COUNT(*) FROM event_sources WHERE event_id=?', (event_id,)).fetchone()[0]
            if remaining:
                continue
            if 'event_stages' in tables:
                connection.execute('DELETE FROM event_stages WHERE event_id=?', (event_id,))
            if 'events' in tables:
                connection.execute('DELETE FROM events WHERE event_id=?', (event_id,))
            if 'event_ledger' in tables:
                connection.execute('DELETE FROM event_ledger WHERE event_id=?', (event_id,))
    elif 'events' in tables:
        # Older Brain schemas have the event table but no source table.
        connection.execute('DELETE FROM events WHERE memory_id=?', (memory_id,))
    connection.execute('DELETE FROM memories WHERE id=?', (memory_id,))


def apply_restore_tombstones(connection, markers):
    """Apply original deletion markers to a staged, offline database in one write."""
    ensure_schema(connection)
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    connection.execute('PRAGMA secure_delete=ON')
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        for memory_id, deleted_at, reason_hash in markers:
            _erase_memory(connection, memory_id, tables)
            connection.execute(
                'INSERT OR IGNORE INTO tombstones(memory_id,deleted_at,reason_hash) VALUES(?,?,?)',
                (memory_id, deleted_at, reason_hash))
        apply_digest(connection)


def hard_delete(connection, memory_id, reason=''):
    """Erase sensitive content, keep only the minimal marker that prevents resurrection."""
    ensure_schema(connection)
    if not connection.execute('SELECT 1 FROM memories WHERE id=?', (memory_id,)).fetchone():
        return {'status': 'missing', 'memory_id': memory_id}
    try:
        connection.execute('BEGIN IMMEDIATE')
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        _erase_memory(connection, memory_id, tables)
        connection.execute('INSERT OR REPLACE INTO tombstones(memory_id,deleted_at,reason_hash) '
                           'VALUES(?,?,?)', (memory_id, now(), _sha(reason)[:16]))
        connection.execute("DELETE FROM delete_requests WHERE request_id=?", ('confirmed:' + memory_id,))
        _journal(connection, 'hard_delete', memory_id, {'reason_hash': _sha(reason)[:16]}, 'saved')
        apply_digest(connection)
        connection.commit()
    except Exception as exc:
        _rolled_back(connection, exc)
        raise
    return {'status': 'saved', 'memory_id': memory_id, 'tombstone': True}


def restore_version(connection, memory_id, seq, *, vector=None, embedder=None):
    ensure_schema(connection)
    row = connection.execute('SELECT old_content FROM versions WHERE memory_id=? AND seq=?',
                             (memory_id, seq)).fetchone()
    if row is None:
        raise KeyError('version')
    old_content = row[0] or ''
    changes = {'body': old_content}
    if isinstance(old_content, str) and old_content.startswith('---\n'):
        from veil.brain.storage.veil_brain import parse_frontmatter
        meta, body = parse_frontmatter(old_content)
        if body.strip():
            changes = {'body': body.strip()}
            title = meta.get('title') or meta.get('name')
            if isinstance(title, str) and title.strip():
                changes['title'] = title.strip()[:100]
    return update_memory(connection, memory_id, changes, vector=vector,
                         embedder=embedder, operation_reason='restore version %s' % seq)


def apply_merge_into(connection, source_id, target_id, reason=''):
    """Archive a duplicate within the caller's transaction."""
    if source_id == target_id:
        raise ValueError('cannot merge a memory into itself')
    if not connection.execute('SELECT 1 FROM memories WHERE id=?', (target_id,)).fetchone():
        raise KeyError(target_id)
    connection.execute("UPDATE memories SET bucket='archive',type='archived' WHERE id=?", (source_id,))
    connection.execute(
        "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json,merged_into) "
        "VALUES(?,0,'[]','[]',?) ON CONFLICT(memory_id) DO UPDATE SET merged_into=excluded.merged_into",
        (source_id, target_id))
    # One canonical merge event: kind 'merged_into', target in 'to'. The fold functions still
    # accept the historical 'merged' + 'merged_into' form already on disk.
    _sidecar(connection, source_id, 'merged_into', raw={'memory_id': source_id,
                                                        'kind': 'merged_into',
                                                        'to': target_id,
                                                        'reason_hash': _sha(reason)[:16]})
    _journal(connection, 'merge', source_id, {'target': target_id}, 'saved')

def merge_into(connection, source_id, target_id, reason=''):
    ensure_schema(connection)
    try:
        connection.execute('BEGIN IMMEDIATE')
        apply_merge_into(connection, source_id, target_id, reason)
        apply_digest(connection)
        connection.commit()
    except Exception as exc:
        _rolled_back(connection, exc)
        raise
    return {'status': 'saved', 'memory_id': source_id, 'merged_into': target_id}


def retry_pending_vectors(connection, embedder):
    ensure_schema(connection)
    rows = connection.execute("SELECT id,body FROM memories WHERE vector_state='pending' "
                              "AND is_deleted=0 AND is_tombstone=0").fetchall()
    saved = 0
    model = embedding_model_of(embedder)
    stored_model = _meta_model(connection)
    if rows and stored_model and model and stored_model != model:
        # P6-S1 post-merge review: after an embedding-model switch the stored vectors (and the
        # recorded model) are incompatible. Embedding every pending body before the compatibility
        # check would pay for vectors that can never be stored, on every retry, forever. Wait for
        # the explicit operator reindex instead; no request, no write, no lock held.
        return {'retried': 0, 'saved': 0, 'pending': len(rows),
                'blocked': 'embedding_model_mismatch',
                'stored_model': stored_model, 'current_model': model}
    for memory_id, body in rows:
        try:
            values = _valid_vector(embedder(body))
        except Exception:
            values = None
        if not values:
            continue
        # P6-S2 review: the embedding call runs outside the role write lock, so the body may have
        # been rewritten (or already indexed) while we waited. Only write the vector and mark the
        # row ready when it still holds the body we embedded and is still pending; a newer body
        # must never be replaced by this stale vector.
        try:
            connection.execute('BEGIN IMMEDIATE')
        except sqlite3.Error:
            continue
        try:
            current = connection.execute(
                "SELECT body,vector_state FROM memories WHERE id=? AND is_deleted=0 "
                "AND is_tombstone=0", (memory_id,)).fetchone()
            if not current or current[0] != body or current[1] != 'pending':
                connection.rollback()
                continue
            values, state, rejected = _vector_compat(connection, values, 'ready', model)
            if not values:
                connection.rollback()
                continue
            blob = _vector_blob(values)
            connection.execute('INSERT OR REPLACE INTO vectors(memory_id,dim,vector,vector_sha256,'
                               'updated_at,content_hash) VALUES(?,?,?,?,?,?)',
                               (memory_id, len(values), blob, _sha(blob), now(), _sha(body)))
            connection.execute("UPDATE memories SET vector_state='ready' "
                               "WHERE id=? AND body=? AND vector_state='pending'", (memory_id, body))
            apply_digest(connection)
            connection.commit()
        except Exception:
            try:
                connection.rollback()
            except sqlite3.Error:
                pass
            continue
        saved += 1
    return {'retried': len(rows), 'saved': saved, 'pending': len(rows) - saved}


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
    try:
        connection.execute('BEGIN IMMEDIATE')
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
        apply_digest(connection)
        connection.commit()
    except Exception as exc:
        _rolled_back(connection, exc)
        raise
    return {'model': model, 'vectors_cleared': int(cleared),
            'memories_marked_pending': int(live)}


def get_memory(connection, memory_id):
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute('SELECT * FROM memories WHERE id=?', (memory_id,)).fetchone()
        return dict(row) if row else None
    finally:
        connection.row_factory = None


def add_source(connection, memory_id, via, when=None):
    """Record one save/rewrite source in Brain's sidecar state, capped like Sidecar.all().

    The caller commits: this runs inside the same sidecar append as the event itself.
    """
    from veil.brain.memory_sidecar import SOURCES_KEPT
    row = connection.execute('SELECT sources_json FROM sidecar_state WHERE memory_id=?',
                             (memory_id,)).fetchone()
    sources = []
    if row and row[0]:
        try:
            sources = json.loads(row[0])
        except ValueError:
            sources = []
    sources = [*sources, {'time': when or now(), 'via': via}][-SOURCES_KEPT:]
    connection.execute(
        "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json) VALUES(?,0,'[]',?) "
        'ON CONFLICT(memory_id) DO UPDATE SET sources_json=excluded.sources_json',
        (memory_id, json.dumps(sources, ensure_ascii=False)))


def _set_link(connection, memory_id, target_id, *, present):
    """Record a 'this continues that' link in Brain's sidecar state."""
    row = connection.execute('SELECT links_json FROM sidecar_state WHERE memory_id=?',
                             (memory_id,)).fetchone()
    links = []
    if row and row[0]:
        try:
            links = json.loads(row[0])
        except ValueError:
            links = []
    if present and target_id not in links:
        links.append(target_id)
    elif not present:
        links = [value for value in links if value != target_id]
    connection.execute(
        "INSERT INTO sidecar_state(memory_id,locked,links_json,sources_json) VALUES(?,0,?,'[]') "
        'ON CONFLICT(memory_id) DO UPDATE SET links_json=excluded.links_json',
        (memory_id, json.dumps(links, ensure_ascii=False)))
    if present:
        _sidecar(connection, memory_id, 'link', raw={'to': target_id})


def link(connection, memory_id, target_id):
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        _set_link(connection, memory_id, target_id, present=True)
        apply_digest(connection)


def committed_write_claim(db_path, operation_id):
    """Only the exact operation's transaction can prove this write."""
    try:
        from contextlib import closing
        uri = Path(db_path).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            return connection.execute(
                "SELECT 1 FROM write_journal WHERE operation IN ('create', 'update') "
                "AND json_extract(detail_json, '$.operation_id') = ? LIMIT 1",
                (operation_id,)).fetchone() is not None
    except (sqlite3.Error, OSError):
        return False
