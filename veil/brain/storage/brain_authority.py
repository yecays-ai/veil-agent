"""Brain write authority, database initialization, and sidecar state access.

Brain SQLite (brain_writer / brain_read / brain_events) is the sole memory authority.
Search and recall policy live in veil.brain.recall — never imported here.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from threading import Lock
import time
from typing import NamedTuple
from weakref import WeakValueDictionary

from veil.brain.storage import brain_events, brain_writer
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_read import (
    BrainRead, effective_memory_body, linked_events, memory_edit_guards, memory_story, read_dream_memories, stage_reasons,
)
from veil.brain.storage.primitives import ACTIVE_MEMORY_SQL, SCHEMA, card_revision, direct_source_key, event_edit_state, is_finished, recall_visible, reopened

dream_writes = ContextVar('dream_writes', default=None)


def _check_erased_source(db, source_key):
    if source_key and db.execute(
            "SELECT 1 FROM write_journal w JOIN json_each(w.detail_json,'$.source_keys') k "
            "WHERE w.operation='hard_delete' AND k.value=? LIMIT 1", (source_key,)).fetchone():
        raise ProjectionLocked('This exact source and entry were permanently deleted. Nothing was saved.')


def _record_dream_write(db, key):
    # Use this transaction's version, never a later panel edit.
    if key and (writes := dream_writes.get()) is not None:
        for card in read_dream_memories(db, key, metadata_only=True):
            writes[key] = card['fingerprint']


class BrainDatabaseProblem(RuntimeError):
    """The role has data but its Brain database cannot be used safely."""


class WriteReceipt(NamedTuple):
    reply: str
    seq: int
    operation_id: str
    memory_id: str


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
    """A local authority check rejected the write before any storage transaction could commit."""
    not_sent = True


class AmbiguousMemoryPassage(LocalWriteNotSent):
    """An exact replacement requires a single match."""


# ---------- First-run database initialization & validation ----------

def _role_has_files(store, role):
    root = Path(store.root) / role
    if not root.exists():
        return False
    try:
        startup = {root / n for n in ('brain-write.lock', 'models.json.lock', 'capabilities.json')}
        return any(p.is_file() and p not in startup for p in root.rglob('*'))
    except OSError:
        return True


def _validate_existing(path):
    try:
        conn = sqlite3.connect(str(Path(path)), timeout=10)
    except sqlite3.Error as exc:
        raise BrainDatabaseProblem(f'brain.db 无法打开（{type(exc).__name__}）；请从备份恢复，不要创建空库。') from exc
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'memories' not in tables:
            raise BrainDatabaseProblem('brain.db 存在但缺少 memories 表；请从备份恢复，不要重建空库。')
        check = conn.execute('PRAGMA quick_check').fetchone()
        if not check or check[0] != 'ok':
            raise BrainDatabaseProblem('brain.db 完整性检查失败；请从备份恢复，不要删除或重建这个文件。')
    except sqlite3.DatabaseError as exc:
        raise BrainDatabaseProblem(f'brain.db 不是可用的 Brain 数据库（{type(exc).__name__}）；请从备份恢复，不要重建空库。') from exc
    finally:
        conn.close()


def initialize(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    try:
        conn.executescript(SCHEMA)
        brain_writer.ensure_schema(conn)
        brain_events.ensure_schema(conn)
        from veil.brain.storage.brain_migrate import MIGRATIONS
        conn.executemany("INSERT INTO meta(key,value) VALUES(?,'1')", ((key,) for key in MIGRATIONS))
        check = conn.execute('PRAGMA quick_check').fetchone()
        if not check or check[0] != 'ok':
            raise BrainDatabaseProblem('新建 brain.db 后完整性检查失败；请从备份恢复。')
        conn.commit()
        brain_writer.refresh_digest(conn)
    except Exception:
        conn.rollback()
        conn.close()
        path.unlink(missing_ok=True)
        raise
    conn.close()
    return str(path)


def prepare_brain_database(store, role):
    db_path = Path(store.root) / role / 'brain.db'
    with write_lock(store, role):
        if db_path.is_file():
            _validate_existing(db_path)
            return str(db_path)
        if _role_has_files(store, role):
            raise BrainDatabaseProblem('角色数据目录里已有其他文件，但 brain.db 缺失。为避免用空库掩盖数据丢失，已停止；请从备份恢复 brain.db（不要先创建空文件），确认后再启动。')
        return initialize(db_path)


# ---------- Sidecar flag facade ----------

class Sidecar:
    def __init__(self, store, role_id, clock=None):
        self.store, self.role_id, self.db = store, role_id, Path(store.root) / role_id / 'brain.db'

    def _add(self, memory_id, kind, **fields):
        with write_lock(self.store, self.role_id), closing(brain_writer.connect_write(self.db)) as conn:
            brain_writer.save_sidecar(conn, {'memory_id': memory_id, 'kind': kind, **fields})

    def get(self, memory_id):
        with BrainRead(self.db) as reader:
            return reader.state(memory_id)

    def locked(self, memory_id):
        return self.get(memory_id)['locked']

    def set_locked(self, memory_id, locked):
        self._add(memory_id, 'lock' if locked else 'unlock')

    def seen(self, memory_id):
        self._add(memory_id, 'seen')

    def link(self, memory_id, to):
        self._add(memory_id, 'link', to=to)


_claimed_writes, _claims_guard = WeakValueDictionary(), Lock()


def _sync_event_metadata(conn, event_id, changes, stamp, panel_edit, *, body_changed):
    title = changes.get('title')
    if not (title or body_changed or 'why_remembered' in changes):
        return False
    event = next(iter(brain_events.read_rows(conn, 'events', event_id)), None)
    if not event:
        return False
    event['updated_at'] = stamp
    if 'why_remembered' in changes:
        # Clearing today's reason must not erase the historical stage or revive it as a fallback.
        if changes['why_remembered']:
            event.pop('why_cleared', None)
        else:
            event['why_cleared'] = True
    if title is not None:
        event['title'] = title
        if panel_edit:
            event['title_source'] = 'panel'
    if body_changed:
        if not panel_edit and is_finished(event):
            event = reopened(event)
        event['last_story_at'] = stamp
        brain_events.use_current_body(event)
        if panel_edit:
            event['story_source'] = 'panel'
    return brain_events.upsert_event(conn, event, commit=False, ensure=False)


def trace_changes(args):
    changes = {}
    for key in ('title', 'why_remembered', 'content'):
        value = args.get(key)
        if isinstance(value, str) and (value or key != 'content'):
            changes['body' if key == 'content' else key] = value.strip() if key == 'why_remembered' else value
    if type(args.get('importance')) is int:
        changes['importance'] = args['importance']
    if isinstance(args.get('pinned'), bool):
        changes['pinned'] = args['pinned']
        if args['pinned']:
            changes['importance'] = 10
    return changes


class BrainAuthority:
    def __init__(self, cfg, store):
        self.cfg, self.store = cfg, store
        self.db_path = Path(store.root) / cfg.id / 'brain.db'
        if not self.db_path.is_file():
            raise FileNotFoundError(str(self.db_path))
        self._last_pending_retry, self._pending_vector_cursor = float('-inf'), 0

    @contextmanager
    def _writer(self, timeout=None):
        with write_lock(self.store, self.cfg.id, timeout=timeout), closing(brain_writer.connect_write(self.db_path)) as db:
            yield db

    def embedding_model(self):
        return str(((getattr(self.cfg, 'memory', {}) or {}).get('model')) or '').strip()

    def call(self, name, args, embedder=None, *, claim=None, via=None, if_current=None):
        with _claims_guard:
            turn = _claimed_writes.setdefault((self.db_path, claim[1]), Lock()) if claim else nullcontext()
        with turn:
            return self._write(name, args, embedder, claim, via, if_current)

    @staticmethod
    def _find_pending_claim(db, name, fingerprint, legacy_fp):
        pending = db.execute(
            "SELECT seq,detail_json,memory_id FROM write_journal "
            "WHERE json_extract(detail_json,'$.pending_fingerprint') IN (?,?) "
            "ORDER BY json_extract(detail_json,'$.pending_fingerprint') != ? LIMIT 1",
            (fingerprint, legacy_fp, fingerprint),
        ).fetchone()
        if not pending:
            return None
        detail = json.loads(pending[1])
        if 'reply' not in detail or (name == 'hold' and detail['pending_fingerprint'] != fingerprint):
            raise UnconfirmedWrite(detail['operation_id'])
        reply = detail['reply']
        return WriteReceipt(
            EditedMemoryBody(reply) if detail.get('edited') else reply,
            pending[0],
            detail['operation_id'],
            pending[2],
        )

    @staticmethod
    def _prepare_write_body(db, name, args, current, replace):
        if name == 'trace_mem' and args.get('importance') not in (None, 10):
            pinned = args.get('pinned')
            if pinned is True or (pinned is None and current and current['pinned']):
                raise ProjectionLocked('A pinned memory has importance 10. Set pinned=false to lower it.')
        body = args.get('content')
        if replace:
            key, old_s, new_s = args.get('bucket_id'), args.get('old_str'), args.get('new_str')
            if current is None:
                raise LocalWriteNotSent(f'missing memory: {key}')
            live_body = effective_memory_body(db, key, current['body'], archived=current['bucket'] == 'archive')
            if old_s not in live_body:
                raise AmbiguousMemoryPassage('The passage no longer exists. Read the memory again; nothing was changed.')
            if live_body.find(old_s) != live_body.rfind(old_s):
                raise AmbiguousMemoryPassage('The passage is not unique. Choose a longer exact passage; nothing was changed.')
            body = live_body.replace(old_s, new_s, 1)
            args = {**args, 'content': body}
        needs_text = name == 'hold' or replace or (isinstance(body, str) and bool(body))
        if needs_text and (not isinstance(body, str) or not body.strip()):
            raise LocalWriteNotSent('empty memory content')
        skip_embed = (
            not isinstance(body, str)
            or not body
            or (current and current['body'] == body and not args.get('_force_body_sync'))
        )
        return args, body, ((None, None) if skip_embed else None)

    @staticmethod
    def _commit_claimed_write(db, key, result, claim, via, last):
        if via and via != 'edit':
            brain_writer.apply_sidecar(db, {'memory_id': key, 'kind': 'source', 'via': via})
        edited_by_user = (
            via in ('edit', 'rewrite', 'experience-rewrite')
            and db.execute('SELECT 1 FROM sidecar_state WHERE memory_id=? AND lan_edited IS NOT NULL', (key,)).fetchone()
        )
        if edited_by_user:
            brain_writer.apply_sidecar(db, {'memory_id': key, 'kind': 'peter_after_lan'})
        row = None
        if claim:
            operation_id, fingerprint, _ = claim
            detail = {
                'operation_id': operation_id,
                'pending_fingerprint': fingerprint,
                'reply': str(result),
                'edited': isinstance(result, EditedMemoryBody),
            }
            receipt = db.execute(
                "UPDATE write_journal SET detail_json=json_patch(detail_json,?) WHERE seq="
                "(SELECT seq FROM write_journal WHERE seq>? ORDER BY seq LIMIT 1) RETURNING seq",
                (json.dumps(detail), last),
            ).fetchone()
            row = receipt[0] if receipt else brain_writer._journal(db, 'noop', key, detail, 'saved')
        _record_dream_write(db, key)
        return row

    def _write(self, name, args, embedder, claim, via, if_current):
        if name not in ('hold', 'trace_mem'):
            raise ValueError(f'unsupported authority tool: {name}')
        operation_id, fingerprint, legacy_fp = claim or (None, None, None)
        embed = method if callable(method := getattr(embedder, 'embed', None)) else embedder
        key, old_s, new_s = args.get('bucket_id'), args.get('old_str'), args.get('new_str')
        replace = name == 'trace_mem' and isinstance(old_s, str) and bool(old_s) and isinstance(new_s, str)
        vector = snapshot = None
        while True:
            with self._writer() as db:
                if claim and (receipt := self._find_pending_claim(db, name, fingerprint, legacy_fp)) is not None:
                    return receipt
                current = None
                if key:
                    cursor = db.cursor()
                    cursor.row_factory = sqlite3.Row
                    current = cursor.execute(
                        'SELECT body,title,why_remembered,importance,pinned,bucket,type,is_deleted,is_tombstone '
                        'FROM memories WHERE id=?',
                        (key,),
                    ).fetchone()
                if (vector is not None and current != snapshot) or (if_current and not if_current()):
                    conflict = brain_writer.WriteConflict(key)
                    conflict.not_sent = True
                    raise conflict
                if vector is None:
                    snapshot = current
                    args, body, vector = self._prepare_write_body(db, name, args, current, replace)
                if vector is not None:
                    with brain_writer._write_tx(db):
                        last = db.execute('SELECT coalesce(max(seq),0) FROM write_journal').fetchone()[0] if claim else 0
                        handler = self._hold if name == 'hold' else self._trace
                        result, ready, key = handler(db, args, vector, brain_writer.embedding_model_of(embed))
                        row = self._commit_claimed_write(db, key, result, claim, via, last)
                    break
            vector = brain_writer._vector(body, None, embed)
        if ready and embed is not None:
            self._retry_pending(embed)
        return WriteReceipt(result, row, operation_id, key) if claim else result

    def acknowledge(self, seq, operation_id):
        with self._writer() as db, db:
            db.execute(
                "UPDATE write_journal SET detail_json=json_remove(detail_json,'$.pending_fingerprint','$.reply','$.edited') "
                "WHERE seq=? AND json_extract(detail_json,'$.operation_id')=?",
                (seq, operation_id),
            )

    def _retry_pending(self, embed):
        with suppress(Exception):
            with self._writer(timeout=0) as db:
                now = time.monotonic()
                if now - self._last_pending_retry < 60 or not db.execute(
                    f"SELECT 1 {brain_writer.PENDING_VECTORS} LIMIT 1"
                ).fetchone():
                    return
                self._last_pending_retry = float('inf')
            try:
                self._pending_vector_cursor = brain_writer.retry_pending_vectors(
                    self._writer, embed, model=self.embedding_model(), after=self._pending_vector_cursor,
                )['cursor']
            finally:
                self._last_pending_retry = now

    def _hold(self, db, args, vector, model):
        link, pinned = args.get('link_to'), args.get('pinned') is True
        if link and not db.execute(f'SELECT 1 FROM memories m WHERE m.id=? AND {ACTIVE_MEMORY_SQL}', (link,)).fetchone():
            raise LocalWriteNotSent('link target no longer available')
        result = brain_writer.apply_create_memory(
            db,
            {
                'body': args['content'],
                'title': args.get('title'),
                'type': args.get('type'),
                'importance': 10 if pinned else args.get('importance'),
                'pinned': pinned,
                'why_remembered': args.get('why_remembered'),
                'meaning': args.get('meaning'),
            },
            vector=vector[0],
            state=vector[1],
            embedder_model=model,
        )
        key, status = result['memory_id'], result['status']
        if link and link != key:
            brain_writer._set_link(db, key, link, present=True)
        return f'新建→{key}{self._pending_notice(status)}', status == 'saved' and vector[1] == 'ready', key

    @staticmethod
    def _pending_notice(status):
        return '（正文已保存，检索索引待重试）' if status == 'saved_index_pending' else ''

    @staticmethod
    def _record_trace_revision(conn, memory_id, event, changes, res, revision):
        revision_id = revision.get('revision_id') or revision.get('source_key') or f'rev-{res["version_seq"]}'
        revision = {**revision, 'revision_id': revision_id}
        if res.get('body_changed'):
            revision.setdefault('source_key', direct_source_key(revision.get('source'), changes['body']))
        _check_erased_source(conn, revision.get('source_key'))
        if event:
            refs = {'revision_id': revision['revision_id']}
            if 'title' in changes:
                refs['title_source'] = revision['revision_id']
            conn.execute(
                "UPDATE events SET story_source='tidy',"
                "payload_json=json_patch(COALESCE(payload_json,'{}'),?) WHERE event_id=?",
                (json.dumps(refs), event[0]),
            )
        brain_events.append_ledger(conn, 'event-revision', {
            **revision,
            'memory_id': memory_id,
            **({'event_id': event[0]} if event else {}),
            'at': datetime.now().astimezone().isoformat(),
            'state': 'done',
            'version_seq': res.get('version_seq'),
        })

    def _apply_trace_changes(self, conn, memory_id, args, current, changes, vector, model, *, panel_edit, archive, restore):
        status, body_changed, changed = 'saved', False, False
        event = memory_story(conn, memory_id) if panel_edit or changes.keys() & {'title', 'why_remembered', 'body'} else None
        if event and not panel_edit:
            event_row = brain_events.read_rows(conn, 'events', event[0])[0]
            if event_edit_state(current.get(memory_id), event_row) == 'edited':
                raise ProjectionLocked('This event was edited on the memory page; nothing was changed.')
        if changes:
            effective = (
                effective_memory_body(conn, memory_id, current[memory_id]['body'], archived=current[memory_id]['bucket'] == 'archive')
                if memory_id in current else None
            )
            brain_writer._check_expected_sha(
                conn,
                memory_id,
                str(args.get('expected_sha256') or ''),
                story=effective if effective and effective != current[memory_id]['body'] else None,
            )
            res = brain_writer.apply_update_memory(
                conn,
                memory_id,
                changes,
                vector=vector[0],
                state=vector[1],
                operation_reason=args.get('edit_reason') or 'trace',
                archive_raw=bool(args.get('archive_raw')),
                restoring=panel_edit and args.get('_restoring', False),
                force_version=bool(args.get('_seen_revisions')),
                event_id=event[0] if event else '',
                embedder_model=model,
            )
            status, body_changed, changed = res['status'], res.get('body_changed', False), res.get('changed', False)
            revision = args.get('_revision') or ({'source': {}} if event and (body_changed or 'title' in changes) and not panel_edit else None)
            if changed and revision:
                self._record_trace_revision(conn, memory_id, event, changes, res, revision)
        if archive:
            brain_writer.apply_set_state(conn, memory_id, archived=True)
        if restore:
            changed_origin = conn.execute(
                "SELECT 1 FROM events WHERE memory_id=? AND json_extract(payload_json,'$.closed_reason')='source_changed'",
                (memory_id,),
            ).fetchone()
            if changed_origin:
                raise ProjectionLocked('原消息已变更，这份自动整理的旧稿已失效，不能恢复为活跃记忆。')
            brain_writer.apply_set_state(conn, memory_id, archived=False)
        stamp = datetime.now().astimezone().isoformat()
        event_changed = event and changed and _sync_event_metadata(conn, event[0], changes, stamp, panel_edit, body_changed=body_changed)
        if panel_edit and (body_changed or event_changed or 'why_remembered' in changes or (not event and changes)):
            brain_writer.apply_sidecar(conn, {'memory_id': memory_id, 'kind': 'lan_edit', 'time': stamp})
        return status, body_changed, changed or archive or restore

    @staticmethod
    def _merge_events(conn, cards, target, sources):
        keys = [target, *sources]
        if not all(recall_visible(cards.get(k)) for k in keys):
            raise ProjectionLocked('Merge needs active memories. Nothing changed. Search again.')
        cols = {row[1] for row in conn.execute('PRAGMA table_info(events)')}
        events = linked_events(conn, keys, 'status', cols=cols, include_retired=True)
        if (any(cards[k]['locked'] or cards[k]['lan_edited'] for k in keys)
                or any(status in ('closed', 'merged') for _, status in events.values())):
            raise ProjectionLocked('Cannot merge a locked, user-edited, closed or merged memory.')
        if events and brain_events.has_unfinished_stages(conn, [eid for eid, _ in events.values()]):
            raise ProjectionLocked('Cannot merge an unfinished experience.')
        return events

    def _trace(self, conn, args, vector, model):
        memory_id = args.get('bucket_id')
        if not isinstance(memory_id, str) or not memory_id:
            raise LocalWriteNotSent('missing bucket_id')
        if 'merge_into' in args or 'target_id' in args:
            raise LocalWriteNotSent('Use the target and merge_ids with combined content.')
        changes = trace_changes(args)
        panel_edit = bool(args.get('_panel_edit'))
        archive, restore = args.get('archive') in (1, True), args.get('restore') in (1, True)
        seen_revisions = args.get('_seen_revisions') or {}
        sources = seen_revisions.keys() - {memory_id}
        current = memory_edit_guards(conn, {memory_id, *sources})
        if not panel_edit and any(row['locked'] for row in current.values()):
            raise ProjectionLocked('This memory was locked on the memory page; nothing was changed.')
        if sources:
            if memory_id not in seen_revisions or not changes.get('body') or archive or restore or panel_edit:
                raise LocalWriteNotSent('Merge needs complete versions of target and sources, with combined content.')
            merge_events = self._merge_events(conn, current, memory_id, sources)
            for key, revision in seen_revisions.items():
                effective = effective_memory_body(conn, key, current[key]['body'])
                brain_writer._check_expected_sha(conn, key, revision, story=effective, require_full=True)
            # Promote only when necessary to keep the source event stages in a real event.
            if not memory_story(conn, memory_id) and any(memory_story(conn, key) for key in sources):
                target = brain_writer.resolve_or_promote_target(conn, memory_id)
                if not target or target.get('memory_id') != memory_id:
                    raise ProjectionConflict('Cannot merge into this memory without preserving the event stages.')
        status, body_changed, changed = (
            self._apply_trace_changes(
                conn, memory_id, args, current, changes, vector, model,
                panel_edit=panel_edit, archive=archive, restore=restore,
            )
            if (changes or archive or restore) else ('saved', False, False)
        )
        if sources:
            if event_ref := memory_story(conn, memory_id):
                event = brain_events.read_rows(conn, 'events', event_ref[0])[0]
                self._apply_event_merge(conn, event, {key: current[key] for key in sources}, merge_events)
                brain_events.upsert_event(conn, event, commit=False, ensure=False)
            else:
                for src in sources:
                    brain_writer.apply_merge_into(conn, src, memory_id, 'memory merge')
        reply = (f'已更新→{memory_id}{self._pending_notice(status)}' if changed or sources
                 else f'Memory {memory_id} is unchanged; nothing was written.')
        if sources:
            reply += f' Merged and archived {len(sources)} source memories.'
        return (EditedMemoryBody(reply) if body_changed else reply), status == 'saved' and vector[1] == 'ready', memory_id

    def write_event_rows(self, write):
        with self._writer() as db, brain_writer._write_tx(db):
            return write(db)

    @staticmethod
    def _verify_bundle_preconditions(conn, event, stage, memory_id, seen_event, seen_body, body):
        if seen_event is not ... and next(iter(brain_events.read_rows(conn, 'events', event['event_id'])), None) != seen_event:
            raise ProjectionConflict('event changed concurrently')
        if stage:
            _check_erased_source(conn, stage.get('source_key'))
            already = conn.execute(
                "SELECT 1 FROM event_stages WHERE stage_id=? AND state IN ('committed','superseded')",
                (stage['stage_id'],),
            ).fetchone()
            if already:
                raise ProjectionConflict('stage already resolved')
        target = memory_edit_guards(conn, (memory_id,)).get(memory_id) if memory_id else None
        reviewed = seen_event if isinstance(seen_event, dict) else {}
        if memory_id and event_edit_state(target, reviewed):
            raise ProjectionLocked('This experience is locked or edited on the memory page; nothing was changed.')
        live = None
        if target is not None and (seen_body is not None or body):
            live = effective_memory_body(conn, memory_id, target['body'], archived=target['bucket'] == 'archive')
            if seen_body is not None and live.strip() != str(seen_body).strip():
                raise ProjectionConflict('event projection changed concurrently')
        return target, live

    @staticmethod
    def _write_bundle_body(conn, event, memory_id, target, live, body, title, why_remembered,
                           importance, pinned, vector, state, embed_model, operation_reason, archive_raw):
        changes = {
            'body': body,
            **({'title': title[:100]} if title else {}),
            **({'why_remembered': why_remembered} if why_remembered else {}),
        }
        if memory_id:
            result = brain_writer.apply_update_memory(
                conn, memory_id, changes, vector=vector, state=state,
                operation_reason=operation_reason, embedder_model=embed_model,
                archive_raw=archive_raw, event_id=event['event_id'],
            )
        else:
            changes.update(
                title=(title or event.get('title') or 'Event')[:100],
                importance=10 if pinned is True else importance,
                pinned=pinned is True,
            )
            result = brain_writer.apply_create_memory(
                conn, changes, vector=vector, state=state, embedder_model=embed_model,
            )
            memory_id = result['memory_id']
            event = {**event, 'memory_id': memory_id}
        versions = (
            card_revision({**target, 'body': live}) if target else None,
            card_revision({**(target or {}), **changes}),
        )
        return event, memory_id, result, versions

    def commit_event_bundle(
        self,
        *,
        event,
        stage=None,
        stages=(),
        body=None,
        title='',
        why_remembered='',
        importance=None,
        pinned=None,
        embedder=None,
        operation_reason='经历记忆更新',
        ledger_rows=(),
        seen_body=None,
        seen_event=...,
        archive_raw=True,
        if_current=None,
    ):
        embed = method if callable(method := getattr(embedder, 'embed', None)) else embedder
        memory_id, result, versions = event.get('memory_id'), None, None
        needs_vector = body and body != seen_body
        stale = needs_vector and if_current and not if_current()
        vector, state = brain_writer._vector(body, None, embed) if needs_vector and not stale else (None, None)
        embed_model = brain_writer.embedding_model_of(embed)
        with self._writer() as conn, brain_writer._write_tx(conn):
            if stale or (if_current and not if_current()):
                if stage is None:
                    raise ProjectionConflict('source messages changed')
                brain_events.retire_pending(conn, [stage['stage_id']])
                return None
            target, live = self._verify_bundle_preconditions(
                conn, event, stage, memory_id, seen_event, seen_body, body,
            )
            if body is not None and str(body).strip():
                event, memory_id, result, versions = self._write_bundle_body(
                    conn, event, memory_id, target, live, body, title, why_remembered,
                    importance, pinned, vector, state, embed_model, operation_reason, archive_raw,
                )
            if body:
                event = event.copy()
                brain_events.use_current_body(event)
            brain_events.upsert_event(conn, event, commit=False, ensure=False)
            for item in (*stages, *([stage] if stage is not None else ())):
                brain_events.upsert_stage(conn, item, commit=False, ensure=False)
                if memory_id:
                    conn.execute(
                        'INSERT OR IGNORE INTO event_sources(event_id,ord,memory_id,part) VALUES(?,?,?,?)',
                        (event['event_id'], 0, memory_id, 'projection'),
                    )
                    link = item.get('related_memory_id')
                    if link and link != memory_id and conn.execute(
                        f'SELECT 1 FROM memories m WHERE m.id=? AND {ACTIVE_MEMORY_SQL}', (link,),
                    ).fetchone():
                        brain_writer._set_link(conn, memory_id, link, present=True)
            for kind, row in ledger_rows:
                brain_events.append_ledger(conn, kind, row)
            _record_dream_write(conn, memory_id)
        if embed is not None and (result or {}).get('vector_state') == 'ready':
            self._retry_pending(embed)
        return {
            'memory_id': memory_id,
            'index_pending': (result or {}).get('vector_state') == 'pending',
            'changed': bool(result and result.get('changed', True)),
            'locked': False,
            'event': event,
            '_versions': versions,
        }

    @staticmethod
    def _apply_event_merge(conn, event, sources, events):
        target_id, event_id = event['memory_id'], event['event_id']
        for src_id, card in sources.items():
            if src_id in events:
                old_id = events[src_id][0]
                payload = brain_events.read_rows(conn, 'events', old_id)[0]
                # The archived card keeps its own reason even after its stages move away.
                if not card['why_remembered'] and (why := stage_reasons(conn, [old_id]).get(old_id)):
                    brain_writer.apply_update_memory(conn, src_id, {'why_remembered': why},
                        operation_reason='合并归档保留记忆原因', archive_raw=True, event_id=old_id)
                moved = brain_events.relocate_stages(conn, old_id, event_id)
                brain_events.upsert_event(conn, {**payload, 'status': 'merged', 'merged_from': event_id}, commit=False, ensure=False)
                brain_events.append_ledger(conn, 'event-op', {'at': brain_writer.now(), 'op': 'merge', 'from': old_id, 'into': event_id, 'stages': moved})
            brain_writer.apply_merge_into(conn, src_id, target_id, 'event merge')
        stages = brain_events.read_rows(conn, 'event-stages', event_id, stage_scope='committed')
        event.update(brain_events.stage_summary(stages))


def attach_authority(cfg, store):
    settings = (getattr(cfg, 'memory', {}) or {}).get('brain') or {}
    if isinstance(settings, dict) and settings.get('shadow') is True:
        raise ValueError('Brain 已成为唯一记忆后端，旧影子同步开关必须先移除')
    prepare_brain_database(store, cfg.id)
    return BrainAuthority(cfg, store)


def prepare_write_receipts(memory):
    authority = memory.brain_authority
    with write_lock(memory.store, memory.cfg.id), closing(brain_writer.connect_write(authority.db_path)) as db:
        with db:
            if (key := db.execute("SELECT value FROM meta WHERE key='write_fingerprint_key'").fetchone()) is None:
                secret = db.execute('SELECT randomblob(32)').fetchone()[0]
                db.execute("INSERT INTO meta(key,value) VALUES('write_fingerprint_key',?)", (secret.hex(),))
            else:
                secret = bytes.fromhex(key[0])
            db.execute("CREATE INDEX IF NOT EXISTS pending_write_fingerprint ON write_journal("
                       "json_extract(detail_json,'$.pending_fingerprint')) WHERE json_extract(detail_json,'$.pending_fingerprint') IS NOT NULL")
    return secret
