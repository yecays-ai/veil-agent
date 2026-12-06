"""P2-A: Brain authority adapter for the two write tools used by memory_native.

Only active when [memory.brain] write_authority = true; the shadow worker is then refused. The
storage layer is transactional (brain_writer); Ombre is never called in this mode.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from veil.brain.storage.brain_lock import write_lock

from veil.core.agent_types import RequestNotSent, UserError
from veil.brain.storage import brain_writer
from veil.brain.storage.brain_authority_init import BrainDatabaseProblem, prepare as prepare_brain_database


class ProjectionConflict(RuntimeError):
    """The committed body changed between the caller's read and the bundle transaction."""


class ProjectionLocked(RuntimeError):
    """The projection target was locked between the caller's check and the bundle transaction."""


class LocalWriteNotSent(RuntimeError):
    """A local authority check rejected the write before any storage transaction could commit.

    ``not_sent = True`` lets the caller classify it as a proven no-op instead of a remote
    unknown result: nothing reached the database, so it neither blocks replay nor pauses
    autonomous activity.
    """

    not_sent = True


class BrainAuthority:
    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self.db_path = Path(store.root) / cfg.id / 'brain.db'
        if not self.db_path.is_file():
            raise FileNotFoundError(str(self.db_path))
        self.mutex = threading.Lock()
        self.freeze_path = Path(store.root) / cfg.id / 'brain-write-freeze'
        self._last_pending_retry = 0.0
        self._pending_retry_seconds = 60.0

    def _connect(self):
        connection = sqlite3.connect(str(self.db_path), timeout=30)
        brain_writer.ensure_schema(connection)
        return connection

    @staticmethod
    def _embed_callable(embedder):
        """The writer takes a plain function; retrieval takes an object with .embed().

        Keep the caller's object intact here and convert only where the callee needs it. Converting
        once in call() used to hand a bound function to brain_retrieval, which calls embedder.embed()
        and silently fell back to Ombre (P2-B active recall path).
        """
        if embedder is None:
            return None
        method = getattr(embedder, 'embed', None)
        return method if callable(method) else embedder

    def call(self, name, args, embedder=None, *, operation_id=None):
        if name in ('hold', 'trace'):
            with write_lock(self.store, self.cfg.id):
                if self.freeze_path.exists():
                    raise LocalWriteNotSent('memory writes are frozen for cutover')
                return self._write(name, args, embedder, operation_id)
        if name == 'breath':
            return self.breath()
        if name == 'dream':
            return ''
        if name == 'breath_search':
            return self.breath_search(args.get('query') or '',
                                      args.get('max_results') or 8, embedder,
                                      date_from=str(args.get('date_from') or ''),
                                      date_to=str(args.get('date_to') or ''))
        raise ValueError('unsupported authority tool: %s' % name)

    def _write(self, name, args, embedder, operation_id):
        embed = self._embed_callable(embedder)
        with self.mutex:
            connection = self._connect()
            try:
                if name == 'hold':
                    result = self._hold(connection, args, embed, operation_id)
                elif name == 'trace':
                    result = self._trace(connection, args, embed, operation_id)
                else:
                    raise ValueError('unsupported authority tool: %s' % name)
            finally:
                connection.close()
        if embed is not None:
            # P2-A: a save whose embedding failed is queued as vector_state='pending'. Retry it
            # when an embedder is available again instead of leaving recall blind forever.
            self._retry_pending(embed)
        return result

    def _retry_pending(self, embed):
        now = time.monotonic()
        # 0 means "no retry has happened yet" (and tests use it to force a retry). A fresh
        # runner can have monotonic() below the 60 s interval, so checking 0 as a timestamp
        # would wrongly skip the first retry on the CI machine.
        if self._last_pending_retry and now - self._last_pending_retry < self._pending_retry_seconds:
            return
        # P6-S1 post-merge review: after an embedding-model switch every stored vector belongs to
        # the old model. Skip the retry before taking the write lock / opening a payment path; the
        # explicit embedding_reindex script is the intended operator step, not repeated paid calls.
        model = self.embedding_model()
        stored_model = ''
        try:
            from veil.brain.storage import brain_read
            with brain_read.BrainRead(self.db_path) as reader:
                stored_model = reader.embedding_model()
        except Exception:
            stored_model = ''
        if stored_model and model and stored_model != model:
            return
        self._last_pending_retry = now
        connection = None
        try:
            connection = self._connect()
            brain_writer.retry_pending_vectors(connection, embed)
        except Exception:
            # P6-S2 review: callers invoke this after their bundle already committed. A reconnect or
            # schema failure here must not turn a committed write into a reported failure; the memory
            # simply stays vector_state='pending' for the next retry.
            pass
        finally:
            if connection is not None:
                connection.close()

    def _hold(self, connection, args, embedder, operation_id):
        content = args.get('content') or ''
        target_id = args.get('target_id')
        link_to = args.get('link_to')
        if args.get('merge_ids') or link_to:
            operation_id = None  # The body transaction cannot prove a later merge/link.
        status = 'saved'
        if not isinstance(content, str) or not content.strip():
            raise LocalWriteNotSent('empty memory content')
        if target_id:
            result = brain_writer.update_memory(
                connection, target_id, {'body': content, 'title': args.get('title')},
                embedder=embedder, operation_reason='hold target_id', operation_id=operation_id)
            status = result['status']
            memory_id = result['memory_id']
            for merged in args.get('merge_ids') or []:
                if isinstance(merged, str) and merged != memory_id:
                    try:
                        brain_writer.merge_into(connection, merged, memory_id, 'hold merge')
                    except Exception as exc:
                        raise RuntimeError('memory saved, but merge did not complete') from exc
        else:
            # P2-C: Brain is the write authority; free tags are not generated here.
            # domain/tags from callers are silently dropped so that Brain never accumulates
            # free-text tags.  category defaults to 'unclassified'; governance runs separately.
            pinned = args.get('pinned') is True
            record = {'body': content, 'title': args.get('title') or '',
                      'type': args.get('type') or 'dynamic',
                      'importance': 10 if pinned else (args.get('importance') or 5),
                      'pinned': pinned,
                      'why_remembered': args.get('why_remembered') or '',
                      'meaning': args.get('meaning') or '',
                      'domain': [],
                      'tags': []}
            result = brain_writer.create_memory(connection, record, embedder=embedder, operation_id=operation_id)
            status = result['status']
            memory_id = result['memory_id']
        if isinstance(link_to, str) and link_to and link_to != memory_id:
            brain_writer.link(connection, memory_id, link_to)
        prefix = '新建' if not target_id else '合并'
        return '%s→%s%s' % (prefix, memory_id, self._pending_notice(status))

    @staticmethod
    def _pending_notice(status):
        """P2-A three-state feedback: never call a memory fully saved when its index is pending."""
        return '（正文已保存，检索索引待重试）' if status == 'saved_index_pending' else ''

    def _trace(self, connection, args, embedder, operation_id):
        memory_id = args.get('bucket_id')
        if not isinstance(memory_id, str) or not memory_id:
            raise LocalWriteNotSent('missing bucket_id')
        status = 'saved'
        merge_into = args.get('merge_into')
        if isinstance(merge_into, str) and merge_into:
            # P2-A merge: archive the duplicate copy, never treat it as a normal delete.
            brain_writer.merge_into(connection, memory_id, merge_into, 'tool merge')
            return '已归档→%s' % memory_id
        if args.get('delete'):
            brain_writer.set_state(connection, memory_id, deleted=True,
                                   reason=args.get('delete_reason') or '')
            return '已删除→%s' % memory_id
        body = args.get('content')
        old_str, new_str = args.get('old_str'), args.get('new_str')
        if isinstance(old_str, str) and isinstance(new_str, str) and old_str:
            current = connection.execute('SELECT body FROM memories WHERE id=?', (memory_id,)).fetchone()
            if current is None:
                raise LocalWriteNotSent('missing memory: %s' % memory_id)
            body = current[0].replace(old_str, new_str, 1)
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
        if args.get('archive') or args.get('restore'):
            operation_id = None  # The edit transaction cannot prove a later state change.
        if changes:
            result = brain_writer.update_memory(connection, memory_id, changes, embedder=embedder,
                                                operation_reason=args.get('edit_reason') or 'trace',
                                                why_remembered=args.get('why_remembered') or '',
                                                archive_raw=bool(args.get('archive_raw')),
                                                expected_sha256=str(args.get('expected_sha256') or ''),
                                                operation_id=operation_id)
            status = result['status']
        try:
            if args.get('archive') in (1, True):
                brain_writer.set_state(connection, memory_id, archived=True)
            if args.get('restore') in (1, True):
                brain_writer.set_state(connection, memory_id, archived=False, deleted=False)
        except Exception as exc:
            if changes or (args.get('archive') and args.get('restore')):
                raise RuntimeError('memory operation may have partially completed') from exc
            raise
        return '已更新→%s%s' % (memory_id, self._pending_notice(status))


    def breath(self):
        """Opening list: the same pinned/important visible memories, rendered as Ombre blocks."""
        from veil.brain.storage import brain_read
        with brain_read.BrainRead(self.db_path) as reader:
            query = ('SELECT id,title,name,body,importance,pinned,created FROM memories '
                     'WHERE is_tombstone=0 AND is_deleted=0 '
                     "AND bucket IN ('dynamic','permanent') "
                     "AND (type IS NULL OR type NOT IN ('archived','letter','plan','i','feel')) ")
            try:
                rows = reader.connection.execute(
                    query + "AND id NOT IN (SELECT memory_id FROM delete_requests "
                            "WHERE status='pending') "
                            'ORDER BY pinned DESC, importance DESC, created DESC LIMIT 8').fetchall()
            except sqlite3.OperationalError as exc:
                if 'no such table: delete_requests' not in str(exc).casefold():
                    raise
                rows = reader.connection.execute(
                    query + 'ORDER BY pinned DESC, importance DESC, created DESC LIMIT 8').fetchall()
        return '\n\n'.join('[bucket_id:%s] %s\n%s' % (row['id'], row['title'] or row['name'] or row['id'],
                                                       row['body']) for row in rows)

    def retrieval_settings(self):
        """The operator's [memory.retrieval] weights, not a second hard-coded default (P6-S1 G-A09).

        P6-S6-1: merge the UI-persisted activation switches so Peter's own breath_search uses the
        same optional ordering signal as automatic recall (still off by default).
        """
        from veil.brain.recall import brain_retrieval
        settings = brain_retrieval.load_settings(
            (getattr(self.cfg, 'memory', {}) or {}).get('retrieval'))
        try:
            from veil.brain.memory_weights import load_persisted, settings_from
            persisted = settings_from(load_persisted(self.store, self.cfg.id))
            settings.update({
                'activation_ranking_enabled': bool(persisted['ranking_enabled']),
                'activation_weight': float(persisted['ranking_weight']),
                'activation_half_life_days': int(persisted['decay_half_life_days']),
                'activation_decay_enabled': bool(persisted['decay_enabled']),
            })
        except Exception:
            pass
        return settings

    def embedding_model(self):
        return str(((getattr(self.cfg, 'memory', {}) or {}).get('model')) or '').strip()

    def breath_search(self, query, limit, embedder, *, date_from='', date_to=''):
        """Active search: the same BrainRetrieval path automatic recall uses, including the
        configured weights and the date_from/date_to filter (P6-S1 G-A09)."""
        from veil.brain.recall import brain_retrieval
        text, _meta = brain_retrieval.search_text(
            self.db_path, query, limit=limit, embedder=embedder,
            settings=self.retrieval_settings(), model=self.embedding_model(),
            date_from=date_from, date_to=date_to)
        return text

    def commit_event_bundle(self, *, event, stage=None, projection=None, title='',
                            importance=None, pinned=None, embedder=None,
                            old_story='', operation_reason='事件故事更新',
                            ledger_rows=(), quotes=(), seen_projection=None,
                            locked_event=None, locked_ledger_rows=(), abort_on_locked=False,
                            merge_sources=None, seen_event=...):
        """P6-S2: atomically commit memory projection (single version), event, stage, and ledgers.

        Ticket 453: the caller's locked check runs outside this transaction, so it is re-read inside
        BEGIN IMMEDIATE. A locked target is never rewritten: ``locked_event`` (with
        ``locked_ledger_rows``) is the reviewed-story view to commit instead of the candidate
        projection, and without such a view a locked projection raises ProjectionLocked.
        ``abort_on_locked`` also refuses a projection-less commit so a pending stage stays retryable
        instead of committing a story under a locked memory.
        """
        from veil.brain.storage import brain_events
        embed = self._embed_callable(embedder)
        with write_lock(self.store, self.cfg.id):
            if self.freeze_path.exists():
                raise LocalWriteNotSent('memory writes are frozen for cutover')
            with self.mutex:
                connection = self._connect()
                try:
                    brain_events.ensure_schema(connection)
                    memory_id = event.get('memory_id')
                    result = None
                    locked = False
                    vector, state = (None, None)
                    embed_model = brain_writer.embedding_model_of(embed)
                    if projection is not None and str(projection).strip():
                        vector, state = brain_writer._prepare_memory_vector(projection, None, embed)
                    connection.execute('BEGIN IMMEDIATE')
                    if seen_event is not ...:
                        row = connection.execute('SELECT payload_json FROM events WHERE event_id=?',
                                                 (event['event_id'],)).fetchone()
                        current = json.loads(row[0] or '{}') if row else None
                        if current != seen_event:
                            raise ProjectionConflict('event changed concurrently')
                    if stage is not None and connection.execute(
                            "SELECT 1 FROM event_stages WHERE stage_id=? AND state IN ('committed','superseded')",
                            (stage['stage_id'],)).fetchone():
                        raise ProjectionConflict('stage already resolved')
                    # Ticket 453: the caller's locked check runs before this transaction, so the panel
                    # can lock the target in between. Re-read it under BEGIN IMMEDIATE: never rewrite a
                    # locked body. A prepared reviewed-story view is committed instead; without one a
                    # locked projection is refused so the caller can keep the stage retryable.
                    if memory_id:
                        try:
                            lock_row = connection.execute(
                                'SELECT locked FROM sidecar_state WHERE memory_id=?',
                                (memory_id,)).fetchone()
                        except sqlite3.Error:
                            lock_row = None
                        locked = bool(lock_row and lock_row[0])
                    if locked:
                        if locked_event is not None:
                            event = dict(locked_event)
                            projection = None
                            ledger_rows = tuple(ledger_rows) + tuple(locked_ledger_rows or ())
                        elif abort_on_locked or (projection is not None and str(projection).strip()):
                            raise ProjectionLocked('event projection target is locked')
                    if memory_id and seen_projection is not None:
                        current = connection.execute(
                            'SELECT body FROM memories WHERE id=? AND is_deleted=0 AND is_tombstone=0',
                            (memory_id,)).fetchone()
                        if current is None or current[0].strip() != str(seen_projection).strip():
                            raise ProjectionConflict('event projection changed concurrently')
                    if projection is not None and str(projection).strip():
                        if memory_id:
                            changes = {'body': projection}
                            if title:
                                changes['title'] = title[:100]
                            result = brain_writer.apply_update_memory(
                                connection, memory_id, changes, vector=vector, state=state,
                                operation_reason=operation_reason, embedder_model=embed_model)
                        else:
                            record = {
                                'body': projection,
                                'title': (title or event.get('title') or 'Event')[:100],
                                'type': 'dynamic',
                                'importance': 10 if pinned is True else (importance or 5),
                                'pinned': bool(pinned is True),
                                'domain': [], 'tags': [],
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
                    if old_story and old_story != event.get('story'):
                        brain_events.append_ledger(
                            connection, 'event-version',
                            {'event_id': event['event_id'], 'memory_id': memory_id,
                             'old_story': old_story, 'old_content': None,
                             'at': brain_writer.now()})
                    for kind, row in ledger_rows:
                        brain_events.append_ledger(connection, kind, dict(row))
                    if memory_id:
                        next_quote = connection.execute(
                            'SELECT COALESCE(MAX(ord), -1) + 1 FROM quotes WHERE memory_id=?',
                            (memory_id,)).fetchone()[0]
                        for offset, quote in enumerate(quotes):
                            connection.execute(
                                'INSERT INTO quotes(memory_id,ord,speaker,text) VALUES(?,?,?,?)',
                                (memory_id, int(next_quote) + offset,
                                 quote.get('speaker'), quote.get('text')))
                    brain_writer.apply_digest(connection)
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
                finally:
                    connection.close()
        if embed is not None:
            # Runs after this bundle committed, outside the role write lock (embedding is a network
            # call). retry_pending_vectors re-checks body and vector_state inside its own write
            # transaction, so a concurrent rewrite can never be indexed with a stale vector, and it
            # never raises: a retry failure must not turn a committed write into a reported failure.
            self._retry_pending(embed)
        return {
            'memory_id': (result or {}).get('memory_id') or event.get('memory_id'),
            'index_pending': (result or {}).get('vector_state') == 'pending',
            'changed': bool(result and result.get('changed', True)),
            'locked': locked,
        }

    @staticmethod
    def _apply_event_merge(connection, event, merge_sources):
        """Move committed stages and archive duplicates in the story's transaction."""
        from veil.brain.storage import brain_events
        target_id, event_id = event['memory_id'], event['event_id']
        for source_id, seen in {target_id: None, **merge_sources}.items():
            row = connection.execute(
                """SELECT m.body, s.locked, s.lan_edited FROM memories m
                   LEFT JOIN sidecar_state s ON s.memory_id=m.id
                   WHERE m.id=? AND m.bucket IN ('dynamic','permanent')
                   AND m.is_deleted=0 AND m.is_tombstone=0
                   AND NOT EXISTS (SELECT 1 FROM delete_requests d
                                   WHERE d.memory_id=m.id AND d.status='pending')""",
                (source_id,)).fetchone()
            if row is None or (seen is not None and row[0] != seen):
                raise ProjectionConflict('merge source changed concurrently')
            if row[1]:
                raise ProjectionLocked('merge memory is locked')
            if source_id == target_id:
                continue
            source = connection.execute(
                "SELECT payload_json FROM events WHERE memory_id=? AND status!='merged' "
                "ORDER BY last_at DESC LIMIT 1", (source_id,)).fetchone()
            if source is not None:
                payload = json.loads(source[0])
                old_id = payload['event_id']
                if payload.get('status') == 'closed':
                    raise ProjectionConflict('merge source event is closed')
                if row[2]:
                    saved = payload.get('last_story_at')
                    try:
                        edited = not saved or (datetime.fromisoformat(row[2]).astimezone()
                                               > datetime.fromisoformat(saved).astimezone())
                    except (ValueError, TypeError):
                        edited = True
                    if edited:
                        raise ProjectionLocked('merge source was edited by the user')
                if connection.execute(
                        "SELECT 1 FROM event_stages WHERE event_id=? "
                        "AND state NOT IN ('committed','superseded')", (old_id,)).fetchone():
                    raise ProjectionConflict('merge source has an unfinished stage')
                stages = connection.execute(
                    "SELECT payload_json FROM event_stages WHERE event_id=? AND state='committed'",
                    (old_id,)).fetchall()
                for item in stages:
                    brain_events.upsert_stage(
                        connection, {**json.loads(item[0]), 'event_id': event_id},
                        commit=False, ensure=False)
                payload.update(status='merged', merged_from=event_id)
                brain_events.upsert_event(connection, payload, commit=False, ensure=False)
                brain_events.append_ledger(connection, 'event-op', {
                    'at': brain_writer.now(), 'op': 'merge', 'from': old_id,
                    'into': event_id, 'stages': len(stages),
                })
            brain_writer.apply_merge_into(connection, source_id, target_id, 'event merge')
        stages = [json.loads(row[0]) for row in connection.execute(
            "SELECT payload_json FROM event_stages WHERE event_id=? AND state='committed'", (event_id,))]
        event['stage_count'] = len(stages)
        event['entities'] = sorted({word for row in stages for word in row.get('entities') or ()})[:80]
        times = sorted(row['at'] for row in stages if row.get('at'))
        if times:
            event['first_at'], event['last_at'] = times[0], times[-1]
        event['belief_history'] = brain_events.belief_history(
            sorted(stages, key=lambda row: row.get('at') or row.get('saved_at') or ''))


def _split(value):
    if isinstance(value, str):
        return [part.strip() for part in value.split(',') if part.strip()]
    return list(value or [])


def attach_authority(cfg, store):
    settings = (getattr(cfg, 'memory', {}) or {}).get('brain') or {}
    if isinstance(settings, dict) and settings.get('shadow') is True:
        raise ValueError('Brain 已成为唯一记忆后端，旧影子同步开关必须先移除')
    # P3-1: a brand-new role gets an empty Brain database; an existing role whose database
    # disappeared or is damaged fails here, before any Memory object can hide the loss.
    prepare_brain_database(store, cfg.id)
    return BrainAuthority(cfg, store)



def freeze(store, role):
    path = Path(store.root) / role / 'brain-write-freeze'
    path.parent.mkdir(parents=True, exist_ok=True)
    with write_lock(store, role):
        path.write_text('frozen for cutover', encoding='utf-8')
    return str(path)


def unfreeze(store, role):
    path = Path(store.root) / role / 'brain-write-freeze'
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    return str(path)


def frozen(store, role):
    return (Path(store.root) / role / 'brain-write-freeze').exists()


class _EmbeddingMeter:
    """Count the vector requests a write actually sends, and the usage each one reported."""

    def __init__(self, embedder, fallback_tokens):
        self._inner = embedder
        self._fallback = fallback_tokens
        self.remaining = 12 * fallback_tokens
        self.tokens = []
        self.reported_all = True

    def embed(self, text):
        ceiling = max(self._fallback, len(text[:4000].encode('utf-8')) + 2048)
        if ceiling > self.remaining:
            raise RequestNotSent('No reserved vector budget remains for this input.')
        method = getattr(self._inner, 'embed', None)
        try:
            vector = method(text) if callable(method) else self._inner(text)
        except RequestNotSent:
            raise
        except Exception:
            # The provider may have accepted the request before the failure returned.
            self.tokens.append(ceiling)
            self.remaining -= ceiling
            self.reported_all = False
            raise
        usage = getattr(self._inner, 'usage_tokens', None)
        if type(usage) is int and usage > 0:
            self.tokens.append(usage)
            self.remaining -= usage
        else:
            self.tokens.append(ceiling)
            self.remaining -= ceiling
            self.reported_all = False
        return vector

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _normal_tokens(args):
    return max(8192, len(json.dumps(args, ensure_ascii=False).encode('utf-8')) + 2048)


def _rate(cfg):
    return Decimal(str(cfg.memory['input_cny_per_million']))


def plan_vector_billing(memory, name, args, *, budget, cfg, authority_path, writes_memory):
    """Reserve a vector request only when one can really be sent.

    Returns (reservation, meter, rate, call_embedder, normal_embedding_amount).  For the
    production Brain path the reservation is unsettled if the embedder is unavailable; for the
    legacy child-process seam the old conservative estimate is kept unchanged.
    """
    reservation = meter = rate = normal_embedding_amount = None
    wants_vector = (name in {'hold', 'breath_search'}
                    or (name == 'trace' and (args.get('content') not in (None, '')
                        or any(args.get(key) for key in
                               ('old_str', 'new_str', 'meaning_append', 'meaning_replace')))))
    raw_embedder = None
    if authority_path and wants_vector and callable(getattr(memory, 'embedder', None)):
        try:
            raw_embedder = memory.embedder()
        except Exception:
            raw_embedder = None  # No key/provider: save locally and retry the index later.
    call_embedder = None
    try:
        if budget is not None and cfg is not None:
            if authority_path and raw_embedder is not None:
                # A Brain write is local; only a vector request that is really sent costs money.
                tokens = _normal_tokens(args)
                rate = _rate(cfg)
                meter = _EmbeddingMeter(raw_embedder, tokens)
                try:
                    reservation = budget.estimate(
                        cfg.id, cfg.memory['model'], 12 * tokens, rate)
                except UserError:
                    # 本地正文保存不依赖向量索引：预算不足或向量账本暂时不可用时也要保存，
                    # 索引留待有额度时重试（真正发出请求时才会再记账）。
                    if not writes_memory:
                        raise
                    meter = None
            elif not authority_path and (wants_vector or name == 'dream'):
                # Legacy fake-backend seam: the child process owns the embedding call, so the
                # conservative vector estimate stays exactly as before.
                tokens = _normal_tokens(args)
                rate = _rate(cfg)
                reservation = budget.estimate(
                    cfg.id, cfg.memory['model'], 12 * tokens, rate)
                normal_embedding_amount = Decimal(tokens) * rate / Decimal(1_000_000)
    except Exception:
        # If a later preflight rejects, earlier reservations are known not to have reached the
        # child process and can safely be released.
        if reservation is not None and budget is not None:
            budget.release_estimate(reservation)
        raise
    call_embedder = meter
    if call_embedder is None and raw_embedder is not None and (budget is None or cfg is None):
        call_embedder = raw_embedder
    return reservation, meter, rate, call_embedder, normal_embedding_amount


def _spent(meter, rate, reservation):
    """Actual vector cost, or None when no embedding request left this machine."""
    if meter is None or rate is None or not meter.tokens:
        return None
    spent = sum((Decimal(tokens) * rate / Decimal(1_000_000) for tokens in meter.tokens),
                Decimal(0))
    return min(spent, Decimal(str(reservation[1])))


def _reported_tokens(meter):
    if meter is None or not meter.reported_all or not meter.tokens:
        return None
    total = sum(meter.tokens)
    return total if type(total) is int and total > 0 else None


def settle_vector_billing(budget, reservation, meter, rate, normal_embedding_amount, authority_path):
    """Settle a finished call: local-only releases, sent requests keep their cost."""
    if reservation is None or budget is None:
        return
    if not authority_path:
        budget.settle_estimate(reservation, accounting='embedding-estimate',
                               settled_amount=normal_embedding_amount)
        return
    spent = _spent(meter, rate, reservation)
    if spent is None:
        budget.release_estimate(reservation, accounting='embedding-not-sent')
        return
    budget.settle_estimate(
        reservation,
        accounting='embedding-usage' if meter.reported_all else 'embedding-estimate',
        settled_amount=spent,
        usage_tokens=_reported_tokens(meter))


def settle_vector_failure(budget, reservation, meter, rate, authority_path):
    """Settle a failed call: a sent request with unknown usage keeps the conservative charge."""
    if reservation is None or budget is None:
        return
    if not authority_path:
        # A child-process timeout can happen after the provider accepted a request.
        budget.settle_estimate(reservation, accounting='embedding-estimate')
        return
    spent = _spent(meter, rate, reservation)
    if spent is None:
        budget.release_estimate(reservation, accounting='embedding-not-sent')
    else:
        budget.settle_estimate(reservation, accounting='embedding-usage' if meter.reported_all else 'embedding-estimate',
                               settled_amount=spent, usage_tokens=_reported_tokens(meter))


def reconcile_write_ledger(memory):
    rows = memory.store.read(memory.write_reconciliation)
    submitted = {row.get('operation_id') for row in rows if row.get('status') == 'submitted'}
    pending = {row['operation_id']: row for row in memory.pending_writes
               if row.get('submitted', True) or row['operation_id'] in submitted}
    for row in rows:
        operation_id = row.get('operation_id')
        if row.get('status') == 'submitted' and isinstance(row.get('fingerprint'), str):
            pending[operation_id] = {'operation_id': operation_id,
                                     'fingerprint': row['fingerprint'], 'submitted': True}
        elif row.get('status') in {'confirmed', 'not_submitted'}:
            pending.pop(operation_id, None)
    db_path = getattr(getattr(memory, 'brain_authority', None), 'db_path', None)
    verified = []
    for operation_id in list(pending):
        if db_path is None or not brain_writer.committed_write_claim(db_path, operation_id):
            continue
        try:
            memory.finish_write(operation_id, 'confirmed')
        except Exception:
            continue  # Cannot record the proof now (for example a frozen store): stay fail-closed.
        pending.pop(operation_id, None)
        verified.append(operation_id)
    memory.pending_writes = list(pending.values())
    # Remove the old embedded guard once.  Future state snapshots stay bounded; the
    # append-only operation ledger is its sole durable home.
    if 'pending_writes' in memory.state:
        memory.state.pop('pending_writes', None)
        memory.persist()
    if not memory.pending_writes and getattr(memory, 'runtime_monitor', None) is not None:
        # Only a proof for the original claim clears the fault state; another write's later
        # success can never wash an unknown operation away.
        for operation_id in verified:
            memory.runtime_monitor.observe_memory({'code': 'memory_operation_verified',
                                                   'operation_id': operation_id})
