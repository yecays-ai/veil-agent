"""Brain authority adapter for memory read/write tools.

Brain SQLite (brain_writer / brain_read) is the sole memory authority.
"""
from __future__ import annotations

import json
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from veil.brain.storage.brain_lock import write_lock

from veil.brain.storage import brain_writer
from veil.brain.storage.brain_authority_init import prepare as prepare_brain_database


class EditedMemoryBody(str):
    """The write transaction archived a version and changed the body."""


class ProjectionConflict(RuntimeError):
    """The committed body changed between the caller's read and the bundle transaction."""


class ProjectionLocked(RuntimeError):
    """The projection target was locked between the caller's check and the bundle transaction."""


class UnconfirmedWrite(RuntimeError):
    """A pre-SQLite claim has no authoritative completion receipt."""

    def __init__(self, operation_id):
        self.operation_id = operation_id
        super().__init__('The earlier save is unconfirmed; it was not sent again.')


class LocalWriteNotSent(RuntimeError):
    """A local authority check rejected the write before any storage transaction could commit.

    ``not_sent = True`` lets the caller classify it as a proven no-op instead of a remote
    unknown result: nothing reached the database, so it neither blocks replay nor pauses
    autonomous activity.
    """

    not_sent = True


class AmbiguousMemoryPassage(LocalWriteNotSent):
    """An exact replacement matched more than one possible location."""


def _locked_memory(db, ids):
    return bool(ids and db.execute("SELECT 1 FROM sidecar_state WHERE locked=1 AND "
                                   "memory_id IN (SELECT value FROM json_each(?)) LIMIT 1",
                                   (json.dumps(list(ids)),)).fetchone())


_ACTIVE = ("m.bucket IN ('dynamic','permanent') AND m.type IS NOT 'archived' AND NOT m.is_deleted AND NOT m.is_tombstone "
           "AND NOT EXISTS (SELECT 1 FROM delete_requests d WHERE d.memory_id=m.id AND d.status='pending')")


def _active_memories(db, ids):
    return {key: (body, locked, edited) for key, body, locked, edited in db.execute(
        f"SELECT m.id,m.body,s.locked,s.lan_edited FROM memories m LEFT JOIN sidecar_state s ON s.memory_id=m.id "
        f"WHERE {_ACTIVE} AND m.id IN (SELECT value FROM json_each(?))", (json.dumps(list(ids)),))}


class BrainAuthority:
    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self.db_path = Path(store.root) / cfg.id / 'brain.db'
        if not self.db_path.is_file():
            raise FileNotFoundError(str(self.db_path))
        self._last_pending_retry = 0.0
        self._pending_vector_cursor = 0

    def _connect(self):
        connection = brain_writer.connect_write(self.db_path)
        brain_writer.ensure_schema(connection)
        return connection

    @staticmethod
    def _embed_callable(embedder):
        """The writer takes a plain function; retrieval takes an object with .embed().

        Keep the caller's object intact here and convert only where the callee needs it.
        """
        if embedder is None:
            return None
        method = getattr(embedder, 'embed', None)
        return method if callable(method) else embedder

    def call(self, name, args, embedder=None, *, claim=None, search_rows=False, via=None):
        if name in ('hold', 'trace'):
            return self._write(name, args, embedder, claim, via)
        if name == 'breath_search':
            return self.breath_search(args.get('query') or '',
                                      args.get('max_results') or 8, embedder,
                                      date_from=str(args.get('date_from') or ''),
                                      date_to=str(args.get('date_to') or ''), rows=search_rows)
        raise ValueError('unsupported authority tool: %s' % name)

    def _write(self, name, args, embedder, claim, via):
        operation_id, fingerprint, legacy_fingerprint = claim or (None, None, None)
        embed = self._embed_callable(embedder)
        with write_lock(self.store, self.cfg.id), closing(self._connect()) as db:
            if claim:
                query = ("SELECT seq, detail_json FROM write_journal WHERE "
                         "json_extract(detail_json,'$.pending_fingerprint')=?")
                pending = db.execute(query, (fingerprint,)).fetchone()
                old = not pending and legacy_fingerprint
                if old:
                    pending = db.execute(query, (legacy_fingerprint,)).fetchone()
                if pending:
                    detail = json.loads(pending[1])
                    # An old body-only hold receipt cannot prove a compound hold also linked.
                    if 'reply' not in detail or (old and name == 'hold'):
                        raise UnconfirmedWrite(detail['operation_id'])
                    reply = detail['reply']
                    return (EditedMemoryBody(reply) if detail.get('edited') else reply), pending[0], detail['operation_id']
            body = args.get('content')
            key = args.get('bucket_id')
            old, new = args.get('old_str'), args.get('new_str')
            replace = name == 'trace' and isinstance(old, str) and bool(old) and isinstance(new, str)
            current = (db.execute('SELECT body FROM memories WHERE id=?', (key,)).fetchone()
                       if key and (body or replace) else None)
            if replace:
                if current is None:
                    raise LocalWriteNotSent('missing memory: %s' % key)
                if current[0].find(old) != current[0].rfind(old):
                    raise AmbiguousMemoryPassage('The passage is not unique. Choose a longer exact passage; nothing was changed.')
                body = current[0].replace(old, new, 1)
                args = {**args, 'content': body}
            if name == 'hold' or replace or isinstance(body, str) and body:
                if not isinstance(body, str) or not body.strip():
                    raise LocalWriteNotSent('empty memory content')
            if name == 'trace' and args.get('_panel_edit') and body:
                from veil.brain.event_story import story_projection
                from veil.brain.storage.brain_read import memory_story
                if event := memory_story(db, key):
                    args = {**args, '_panel_event': event[0], '_panel_story': body}
                    body = story_projection(body, args.get('_panel_summary_chars', 0))
                    args['content'] = body
            vector = (brain_writer._vector(body, None, embed) if isinstance(body, str) and body
                      and (current is None or current[0] != body)
                      and not args.get('merge_into') else (None, None))
            with brain_writer._write_tx(db):
                if claim:
                    last = db.execute('SELECT coalesce(max(seq),0) FROM write_journal').fetchone()[0]
                write = self._hold if name == 'hold' else self._trace
                result, ready, key = write(db, args, vector, brain_writer.embedding_model_of(embed))
                if via and via != 'edit':
                    brain_writer.apply_sidecar(db, dict(memory_id=key, kind='source', via=via))
                if via in ('edit', 'rewrite', 'experience-rewrite') and db.execute(
                        'SELECT 1 FROM sidecar_state WHERE memory_id=? AND lan_edited IS NOT NULL', (key,)).fetchone():
                    brain_writer.apply_sidecar(db, dict(memory_id=key, kind='peter_after_lan'))
                if claim:
                    detail = {'operation_id': operation_id, 'pending_fingerprint': fingerprint,
                              'reply': str(result), 'edited': isinstance(result, EditedMemoryBody)}
                    receipt = db.execute(
                        "UPDATE write_journal SET detail_json=json_patch(detail_json,?) WHERE seq="
                        "(SELECT seq FROM write_journal WHERE seq>? ORDER BY seq LIMIT 1) RETURNING seq",
                        (json.dumps(detail), last)).fetchone()
                    row = receipt[0] if receipt else brain_writer._journal(db, 'noop', key, detail, 'saved')
        if ready and embed is not None:
            self._retry_pending(embed)
        return (result, row, operation_id) if claim else result

    def acknowledge(self, seq, operation_id):
        with write_lock(self.store, self.cfg.id), closing(self._connect()) as db, db:
            db.execute("UPDATE write_journal SET detail_json=json_remove(detail_json,"
                       "'$.pending_fingerprint','$.reply','$.edited') WHERE seq=? "
                       "AND json_extract(detail_json,'$.operation_id')=?", (seq, operation_id))

    def _retry_pending(self, embed):
        try:
            with write_lock(self.store, self.cfg.id, timeout=0), closing(self._connect()) as db:
                now = time.monotonic()
                if self._last_pending_retry and now - self._last_pending_retry < 60:
                    return
                if not db.execute("SELECT 1 FROM memories WHERE vector_state='pending' "
                                  "AND is_deleted=0 AND is_tombstone=0 LIMIT 1").fetchone():
                    return
                self._last_pending_retry = now
                result = brain_writer.retry_pending_vectors(
                    db, embed, model=self.embedding_model(), after=self._pending_vector_cursor)
                self._pending_vector_cursor = result['cursor']
        except Exception:
            # The save already committed. Pending rows remain eligible on the next save.
            return

    def _hold(self, db, args, vector, model):
        link = args.get('link_to')
        if link and not db.execute(f'SELECT 1 FROM memories m WHERE m.id=? AND {_ACTIVE}', (link,)).fetchone():
            raise LocalWriteNotSent('link target no longer available')
        pinned = args.get('pinned') is True
        result = brain_writer.apply_create_memory(db, {
            'body': args['content'], 'title': args.get('title'), 'type': args.get('type'),
            'importance': 10 if pinned else args.get('importance'), 'pinned': pinned,
            'why_remembered': args.get('why_remembered'), 'meaning': args.get('meaning'),
        }, vector=vector[0], state=vector[1], embedder_model=model)
        key, status = result['memory_id'], result['status']
        if link and link != key:
            brain_writer._set_link(db, key, link, present=True)
        return f'新建→{key}{self._pending_notice(status)}', status == 'saved' and vector[1] == 'ready', key

    @staticmethod
    def _pending_notice(status):
        """P2-A three-state feedback: never call a memory fully saved when its index is pending."""
        return '（正文已保存，检索索引待重试）' if status == 'saved_index_pending' else ''

    def _trace(self, connection, args, vector, model):
        memory_id = args.get('bucket_id')
        if not isinstance(memory_id, str) or not memory_id:
            raise LocalWriteNotSent('missing bucket_id')
        status = 'saved'
        merge_into = args.get('merge_into')
        body = args.get('content')
        changes = {}
        if isinstance(body, str) and body:
            changes['body'] = body
        if isinstance(args.get('title'), str):
            changes['title'] = args['title']
        if isinstance(args.get('why_remembered'), str) and args['why_remembered']:
            changes['why_remembered'] = args['why_remembered']
        if isinstance(args.get('importance'), int):
            changes['importance'] = args['importance']
        if 'pinned' in args and isinstance(args['pinned'], bool):
            changes['pinned'] = args['pinned']
            if args['pinned']:
                changes['importance'] = 10
        archive = args.get('archive') in (1, True)
        restore = args.get('restore') in (1, True)
        body_changed = False
        seen_bodies = args.get('_seen_bodies') or {}
        if not args.get('_panel_edit') and (changes or archive or restore or merge_into or seen_bodies):
            targets = (memory_id, *seen_bodies, merge_into if isinstance(merge_into, str) else None)
            if _locked_memory(connection, targets):
                raise ProjectionLocked('This memory was locked on the memory page; nothing was changed.')
        if isinstance(merge_into, str) and merge_into:
            # P2-A merge: archive the duplicate copy, never treat it as a normal delete.
            brain_writer.apply_merge_into(connection, memory_id, merge_into, 'tool merge')
            return '已归档→%s' % memory_id, False, memory_id
        if seen_bodies:
            current = _active_memories(connection, seen_bodies)
            for source, seen in seen_bodies.items():
                if source not in current or current[source][0] != seen:
                    raise brain_writer.WriteConflict(source)
        if changes or archive or restore:
            from veil.brain.storage.brain_read import memory_story
            event = memory_story(connection, memory_id) if args.get('_panel_edit') else None
            if args.get('_panel_edit') and body and (event[0] if event else None) != args.get('_panel_event'):
                raise brain_writer.WriteConflict(memory_id)
            story = event[1] if event else None
            next_story = args.get('_panel_story')
            if changes:
                brain_writer._check_expected_sha(
                    connection, memory_id, str(args.get('expected_sha256') or ''), story=story,
                    require_full=bool(next_story))
                result = brain_writer.apply_update_memory(
                    connection, memory_id, changes, vector=vector[0], state=vector[1],
                    operation_reason=args.get('edit_reason') or 'trace',
                    why_remembered=args.get('why_remembered') or '',
                    archive_raw=bool(args.get('archive_raw')),
                    archive_body=story if story and (next_story != story or len(changes) > 1
                                                    or 'body' not in changes) else None,
                    event_id=event[0] if event and next_story and next_story != story else '',
                    embedder_model=model)
                status = result['status']
                body_changed = result.get('body_changed', False)
            if archive:
                brain_writer.apply_set_state(connection, memory_id, archived=True)
            if restore:
                brain_writer.apply_set_state(connection, memory_id, archived=False)
            stamp = datetime.now().astimezone().isoformat() if args.get('_panel_edit') else None
            story_edit = next_story if next_story and next_story != story else None
            title_edit = changes.get('title')
            event_changed = bool(event and (story_edit or title_edit) and connection.execute(
                'UPDATE events SET title=coalesce(?,title),story=coalesce(?,story),updated_at=? '
                'WHERE event_id=? AND (title IS NOT coalesce(?,title) OR ? IS NOT NULL)',
                (title_edit, story_edit, stamp, event[0], title_edit, story_edit)).rowcount)
            body_changed = body_changed or bool(story_edit)
            if stamp and (body_changed or event_changed or archive or (not event and changes)):
                brain_writer.apply_sidecar(connection, {'memory_id': memory_id, 'kind': 'lan_edit', 'time': stamp})
        for source in seen_bodies:
            if source != memory_id:
                brain_writer.apply_merge_into(connection, source, memory_id, 'hold merge')
        reply = '已更新→%s%s' % (memory_id, self._pending_notice(status))
        return (EditedMemoryBody(reply) if body_changed else reply), status == 'saved' and vector[1] == 'ready', memory_id


    def opening_rows(self):
        from veil.brain.storage.brain_read import BrainRead, model_recall_rows
        with BrainRead(self.db_path) as reader:
            rows = model_recall_rows(
                reader.connection, 'id,title,name,body,importance,pinned,created',
                ' ORDER BY pinned DESC, importance DESC, created DESC LIMIT 8')
            return [{'id': row['id'], 'title': row['title'] or row['name'] or row['id'], 'body': row['body']}
                    for row in rows]

    def retrieval_settings(self):
        """The operator's [memory.retrieval] weights, not a second hard-coded default (P6-S1 G-A09)."""
        from veil.brain.recall import brain_retrieval
        return brain_retrieval.load_settings(
            (getattr(self.cfg, 'memory', {}) or {}).get('retrieval'))

    def embedding_model(self):
        return str(((getattr(self.cfg, 'memory', {}) or {}).get('model')) or '').strip()

    def breath_search(self, query, limit, embedder, *, date_from='', date_to='', rows=False):
        """Active search: the same BrainRetrieval path automatic recall uses, including the
        configured weights and the date_from/date_to filter (P6-S1 G-A09)."""
        from veil.brain.recall import brain_retrieval
        search = brain_retrieval.search_rows if rows else brain_retrieval.search_text
        results, _ = search(
            self.db_path, query, limit=limit, embedder=embedder,
            settings=self.retrieval_settings(), model=self.embedding_model(),
            date_from=date_from, date_to=date_to)
        return results

    def write_event_rows(self, write, *, require_unlocked=()):
        with write_lock(self.store, self.cfg.id), closing(self._connect()) as db, brain_writer._write_tx(db):
            if _locked_memory(db, require_unlocked):
                return False
            result = write(db)
            return True if result is None else result

    def commit_event_bundle(self, *, event, stage=None, projection=None, title='',
                            importance=None, pinned=None, embedder=None,
                            old_story='', operation_reason='事件故事更新',
                            ledger_rows=(), seen_projection=None,
                            defer_story=False, allow_locked_stage=False, abort_on_locked=False,
                            merge_sources=None, seen_event=..., archive_raw=False):
        """Commit event, projection and evidence together. Only a new foreground stage may wait on a lock."""
        from veil.brain.storage import brain_events
        embed = self._embed_callable(embedder)
        with write_lock(self.store, self.cfg.id), closing(self._connect()) as connection, connection:
            memory_id = event.get('memory_id')
            result = None
            vector, state = (brain_writer._vector(projection, None, embed)
                             if projection and projection != seen_projection else (None, None))
            embed_model = brain_writer.embedding_model_of(embed)
            connection.execute('BEGIN IMMEDIATE')
            if seen_event is not ...:
                current = next(iter(brain_events.read_rows(connection, 'events', event['event_id'])), None)
                if current != seen_event:
                    raise ProjectionConflict('event changed concurrently')
            if stage is not None and connection.execute(
                    "SELECT 1 FROM event_stages WHERE stage_id=? AND state IN ('committed','superseded')",
                    (stage['stage_id'],)).fetchone():
                raise ProjectionConflict('stage already resolved')
            target = _active_memories(connection, (memory_id,)).get(memory_id) if memory_id else None
            locked = bool(memory_id and (defer_story or target is None or target[1]))
            if locked and allow_locked_stage:
                reviewed = seen_event if isinstance(seen_event, dict) else {}
                fields = ('story', 'story_source', 'story_through_id', 'story_coverage', 'last_story_at')
                event = {**event, **{field: reviewed.get(field) for field in fields},
                         'story_pending': True, 'dirty': True, 'pending_review': True}
                projection = None
                ledger_rows = (*ledger_rows, ('event-review', {
                    'at': stage['saved_at'], 'event_id': event['event_id'],
                    'reason': 'locked event got a new stage; reviewed story waits for unlock'}))
            elif locked and (abort_on_locked or projection is not None):
                raise ProjectionLocked('event projection target is locked')
            if target is not None and seen_projection is not None and target[0].strip() != str(seen_projection).strip():
                raise ProjectionConflict('event projection changed concurrently')
            if projection is not None and str(projection).strip():
                if memory_id:
                    changes = {'body': projection}
                    if title:
                        changes['title'] = title[:100]
                    story_changed = old_story and old_story != event.get('story')
                    result = brain_writer.apply_update_memory(
                        connection, memory_id, changes, vector=vector, state=state,
                        operation_reason=operation_reason, embedder_model=embed_model, archive_raw=archive_raw,
                        archive_body=old_story if story_changed else None,
                        event_id=event['event_id'] if story_changed or projection != seen_projection else '')
                else:
                    record = {
                        'body': projection,
                        'title': (title or event.get('title') or 'Event')[:100],
                        'importance': 10 if pinned is True else importance,
                        'pinned': pinned is True,
                    }
                    result = brain_writer.apply_create_memory(
                        connection, record, vector=vector, state=state,
                        embedder_model=embed_model)
                    memory_id = result['memory_id']
                    event = {**event, 'memory_id': memory_id}
            if merge_sources:
                self._apply_event_merge(connection, event, merge_sources)
            brain_events.upsert_event(connection, dict(event), commit=False, ensure=False)
            if stage is not None:
                brain_events.upsert_stage(connection, dict(stage), commit=False, ensure=False)
                if memory_id:
                    connection.execute(
                        'INSERT OR IGNORE INTO event_sources(event_id,ord,memory_id,part) '
                        'VALUES(?,?,?,?)',
                        (event['event_id'], 0, memory_id, 'projection'))
            if old_story and old_story != event.get('story') and result is None:
                brain_events.append_ledger(
                    connection, 'event-version',
                    {'event_id': event['event_id'], 'memory_id': memory_id,
                     'old_story': old_story, 'old_content': None,
                     'at': brain_writer.now()})
            for kind, row in ledger_rows:
                brain_events.append_ledger(connection, kind, dict(row))
            brain_writer.apply_digest(connection)
        if embed is not None and result and result.get('vector_state') == 'ready':
            self._retry_pending(embed)
        return {
            'memory_id': (result or {}).get('memory_id') or event.get('memory_id'),
            'index_pending': (result or {}).get('vector_state') == 'pending',
            'changed': bool(result and result.get('changed', True)),
            'locked': locked, 'event': event,
        }

    @staticmethod
    def _apply_event_merge(connection, event, merge_sources):
        """Move committed stages and archive duplicates in the story's transaction."""
        from veil.brain.storage import brain_events
        target_id, event_id = event['memory_id'], event['event_id']
        sources = {target_id: None, **merge_sources}
        snapshot = _active_memories(connection, sources)
        for source_id, seen in sources.items():
            row = snapshot.get(source_id)
            if row is None or (seen is not None and row[0] != seen):
                raise ProjectionConflict('merge source changed concurrently')
            if row[1]:
                raise ProjectionLocked('merge memory is locked')
            if source_id == target_id:
                continue
            payload = max(brain_events.read_rows(connection, 'events', memory_id=source_id),
                          key=lambda item: item.get('last_at') or '', default=None)
            if payload is not None:
                old_id = payload['event_id']
                if payload.get('status') == 'closed':
                    raise ProjectionConflict('merge source event is closed')
                from veil.brain.event_story import story_edited_after_save
                from veil.brain.storage.brain_read import record_time
                if row[2] and (not record_time(row[2]) or story_edited_after_save(row[2], payload)):
                    raise ProjectionLocked('merge source was edited by the user')
                if connection.execute(
                        "SELECT 1 FROM event_stages WHERE event_id=? "
                        "AND state NOT IN ('committed','superseded')", (old_id,)).fetchone():
                    raise ProjectionConflict('merge source has an unfinished stage')
                moved = brain_events.relocate_stages(connection, old_id, event_id)
                payload.update(status='merged', merged_from=event_id)
                brain_events.upsert_event(connection, payload, commit=False, ensure=False)
                brain_events.append_ledger(connection, 'event-op', {
                    'at': brain_writer.now(), 'op': 'merge', 'from': old_id,
                    'into': event_id, 'stages': moved,
                })
            brain_writer.apply_merge_into(connection, source_id, target_id, 'event merge')
        stages = brain_events.read_rows(connection, 'event-stages', event_id, stage_scope='committed')
        event.update(brain_events.stage_summary(stages))
        if not event.get('story_pending'):
            event['story_coverage'] = [row['stage_id'] for row in stages]
        event['entities'] = sorted({word for row in stages for word in row.get('entities') or ()})[:80]


def attach_authority(cfg, store):
    settings = (getattr(cfg, 'memory', {}) or {}).get('brain') or {}
    if isinstance(settings, dict) and settings.get('shadow') is True:
        raise ValueError('Brain 已成为唯一记忆后端，旧影子同步开关必须先移除')
    # P3-1: a brand-new role gets an empty Brain database; an existing role whose database
    # disappeared or is damaged fails here, before any Memory object can hide the loss.
    prepare_brain_database(store, cfg.id)
    return BrainAuthority(cfg, store)


def prepare_write_receipts(memory):
    """Upgrade old unsettled claims only; keep the complete original ledger for rollback."""
    authority = memory.brain_authority
    source = Path(memory.store.root) / memory.cfg.id / 'memory/_agent/write-reconciliation.jsonl'
    monitor = memory.runtime_monitor
    fault_id = (getattr(monitor, 'current', {}) or {}).get('operation_id') if monitor else None
    with write_lock(memory.store, memory.cfg.id), closing(authority._connect()) as db:
        with db:
            key = db.execute("SELECT value FROM meta WHERE key='write_fingerprint_key'").fetchone()
            if key is None:
                old_key = source.with_suffix('.key')
                if old_key.exists() or source.exists():
                    secret = old_key.read_bytes()
                    if len(secret) != 32:
                        raise ValueError('invalid legacy write reconciliation key')
                else:
                    secret = db.execute('SELECT randomblob(32)').fetchone()[0]
                db.execute("INSERT INTO meta(key,value) VALUES('write_fingerprint_key',?)", (secret.hex(),))
            else:
                secret = bytes.fromhex(key[0])
            db.execute("CREATE INDEX IF NOT EXISTS pending_write_fingerprint ON write_journal("
                       "json_extract(detail_json,'$.pending_fingerprint')) WHERE "
                       "json_extract(detail_json,'$.pending_fingerprint') IS NOT NULL")
            if source.is_file():
                pending = {}
                for line in source.read_text(encoding='utf-8').splitlines():
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    key = row['operation_id']
                    if row['status'] == 'submitted':
                        pending[key] = row['fingerprint']
                    elif row['status'] in ('confirmed', 'not_submitted'):
                        pending.pop(key, None)
                for key, fingerprint in pending.items():
                    old = db.execute("SELECT seq, operation, memory_id, status FROM write_journal "
                                     "WHERE json_extract(detail_json,'$.operation_id')=? "
                                     "AND operation IN ('create','update','legacy_claim') LIMIT 1", (key,)).fetchone()
                    if not old:
                        brain_writer._journal(db, 'legacy_claim', None, {'operation_id': key,
                                              'pending_fingerprint': fingerprint}, 'unconfirmed')
                    elif old[1] != 'legacy_claim':
                        prefix = '新建→' if old[1] == 'create' else '已更新→'
                        notice = authority._pending_notice('saved_index_pending' if old[3] == 'pending' else 'saved')
                        db.execute("UPDATE write_journal SET detail_json=json_set(detail_json,"
                                   "'$.pending_fingerprint',?,'$.reply',?) WHERE seq=?",
                                   (fingerprint, prefix + old[2] + notice, old[0]))
        if source.is_file():
            # Rename only after COMMIT. An interrupted upgrade can repeat the same op-id checks.
            source.rename(source.with_name(source.name + '.' + str(time.time_ns()) + '.pre-sqlite'))
        if fault_id and db.execute("SELECT 1 FROM write_journal WHERE operation!='legacy_claim' AND "
                                   "json_extract(detail_json,'$.operation_id')=? LIMIT 1", (fault_id,)).fetchone():
            monitor.observe_memory({'code': 'memory_operation_verified', 'operation_id': fault_id})
    return secret
