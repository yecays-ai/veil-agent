"""Brain memory facade: storage, unified search, visibility and failure reporting."""
from __future__ import annotations

import hashlib
import hmac
import json
import queue
import re
import threading
import uuid
from contextlib import closing
from contextlib import contextmanager
from pathlib import Path

from veil.brain.consolidation_state import experience_cap, load_experience_settings
from veil.brain.recall import brain_retrieval
from veil.brain.recall.recall_lifecycle import RecallLifecycle
from veil.brain.recent_experiences import chat_source_guard
from veil.brain.storage import brain_writer
from veil.brain.storage.brain_authority import Sidecar, attach_authority, prepare_write_receipts
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_migrate import migrate_role
from veil.brain.storage.brain_read import BrainRead
from veil.brain.storage.primitives import recall_visible
from veil.core.agent_types import RequestNotSent, UserError

ERASE_NOTE = '记忆文件和程序保存的旧版本都已从硬盘抹掉。'


def memory_dir(root, character):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', character):
        raise ValueError('invalid character')
    root = Path(root).resolve()
    directory = root / character / 'memory'
    if directory.resolve() != directory or not directory.is_relative_to(root):
        raise ValueError('memory directory redirects outside its role')
    return directory


def record_memory(memory, fields, *, events, via, source=None, source_key=''):
    """Choose one write path. An explicit link to a standalone note is not an event."""
    link, settings = fields.get('link_to'), (memory.cfg.memory or {}).get('events')
    target = events.event_for_memory(link) if events and link else None
    from_chat = via == 'experience'
    if events and (from_chat or (isinstance(settings, dict) and (not link or (target and settings.get('enabled', True))))):
        return events.record(fields['content'], fields['title'], why='经历整理' if from_chat else fields.get('why_remembered', ''),
                             importance=fields.get('importance'), pinned=fields.get('pinned'),
                             interpretation=fields.get('meaning', ''), event_id=target,
                             at=(source or {}).get('to'), source=source, source_key=source_key, resume_batch=from_chat,
                             related_memory_id=link if from_chat and not target else None)
    if from_chat:
        raise UserError('经历整理需要事件写入；这批消息尚未保存。')
    return {'memory_id': memory.created_id(memory.call('hold', fields, via=via))}


def revise_memory(memory, memory_id, text, seen, *, events, via, reason, title='', why='',
                  sources=None, source=None, source_key='', archive_raw=False):
    """Revise event or standalone text without writing a second copy of the current body."""
    event_id = None
    if events and via != 'experience-rewrite':
        event_id = events.event_for_memory(memory_id)
    elif events and (event := events.event_row_for_memory(memory_id)) and event.get('status') != 'merged':
        event_id = event['event_id']
    if event_id:
        status = events.revise(event_id, text, title, seen=seen, why=reason, why_remembered=why, merge_sources=sources,
                               source=source, source_key=source_key)
        return status, event_id, None
    if not sources and seen.strip() == text:
        if title or why:
            text = None  # Metadata-only; the transaction still checks the seen body.
        elif memory.content_for(memory_id) == seen:
            return 'unchanged', None, None
    fields = {'bucket_id': memory_id, 'content': text, 'edit_reason': reason,
              '_seen_bodies': {memory_id: seen, **(sources or {})}, 'archive_raw': archive_raw}
    if source and source.get('versions'):
        fields['_source_versions'] = source['versions']
    fields.update((k, v) for k, v in (('title', title), ('why_remembered', why)) if v)
    return 'revised', None, memory.call('trace_mem', fields, via=via)


class Memory(RecallLifecycle):
    def __init__(self, cfg, store, budget, model, *, runtime_monitor=None):
        self.cfg, self.store, self.budget, self.model = cfg, store, budget, model
        try:
            self.brain_authority = attach_authority(cfg, store)
        except Exception as exc:
            raise UserError('Brain 记忆启动失败：%s' % exc) from exc
        try:
            migrate_role(store, cfg.id)
        except Exception as exc:
            raise UserError('事件附账本迁移失败，已停止；原文件仍保留：%s' % exc) from exc
        self.runtime_monitor = runtime_monitor
        memory_dir(store.root, cfg.id)
        self.diagnostics = f'{cfg.id}/memory/_agent/diagnostics.jsonl'
        self.delete_asked = None
        self.reverify_relationship_evidence = None
        if budget is not None:
            budget.reconcile_unsettled({'ombre-model-estimate', 'embedding-estimate', 'memory-extraction'})
        self.mutex = threading.RLock()
        self._fingerprint_key = prepare_write_receipts(self)
        self.messages, self._turn_local = queue.Queue(), threading.local()
        self._init_recall(cfg, store)
        self.native_hidden = self._brain_read(lambda r: r.hidden_lifecycle_ids(), default=set())
        try:
            self.opening = self._read_opening_rows()
        except Exception as exc:
            raise UserError('开场记忆读取失败，请保留记忆库后重开。') from exc
        self._retire_legacy_shadow()

    def _read_opening_rows(self):
        with BrainRead(self.brain_authority.db_path) as reader:
            return reader.opening_rows()

    def event_memory(self, model=None):
        config = self.cfg.memory or {}
        settings = config.get('events')
        explicit = isinstance(settings, dict)
        if not explicit and config.get('experience') is None:
            return None
        with self.mutex:
            if not hasattr(self, '_event_memory'):
                from veil.brain.event_memory import EventMemory

                sidecar = Sidecar(self.store, self.cfg.id, self.budget.clock)

                def daily_cap():
                    exp = (self.cfg.memory or {}).get('experience')
                    fallback = load_experience_settings(exp)['daily_budget_cny'] if exp is not None else None
                    return experience_cap(self.store, f'{self.cfg.id}/experience-memory.json', fallback)
                self._event_memory = EventMemory(
                    self, settings, model=(model if model is not None else self.model)
                    if explicit and settings.get('enabled', True) else None, sidecar=sidecar,
                    budget=self.budget, cost_category='experience_memory', daily_cap=daily_cap)
                self._event_memory.locked = sidecar.locked
            return self._event_memory

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if getattr(self, 'judge', None) is not None:
            self.judge.close()
        if (embedder := getattr(self, '_embedder', None)) is not None and hasattr(embedder, 'close'):
            embedder.close()

    # ---------- Storage read / write & unified active search ----------

    def write_fingerprint(self, args):
        payload = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        return hmac.new(self._fingerprint_key, payload.encode('utf-8'), hashlib.sha256).hexdigest()

    def search(self, query, *, limit=8, date_from='', date_to='', rows=True, use_vectors=True):
        try:
            embedder = self.embedder() if use_vectors else None
        except (AttributeError, RequestNotSent):
            embedder = None
        try:
            return brain_retrieval.active_search(
                self.brain_authority.db_path, query or '', limit=limit or 8, embedder=embedder,
                memory_cfg=getattr(self.cfg, 'memory', None), settings=getattr(self, 'retrieval_settings', None),
                date_from=str(date_from or ''), date_to=str(date_to or ''), rows=rows)
        except Exception as exc:
            self.tool_failure('recall', exc, None)
            raise

    def call(self, name, args, *, search_rows=False, via=None):
        if name == 'recall':
            return self.search(args.get('query') or '', limit=args.get('max_results') or 8,
                               date_from=str(args.get('date_from') or ''), date_to=str(args.get('date_to') or ''), rows=search_rows)
        authority, op_id = self.brain_authority, uuid.uuid4().hex if name in ('hold', 'trace_mem') else None
        try:
            embedder = self.embedder() if name in {'hold', 'trace_mem'} else None
        except (AttributeError, RequestNotSent):
            embedder = None
        try:
            if not op_id:
                return authority.call(name, args, embedder=embedder)
            legacy = (self.write_fingerprint({k: v for k, v in args.items() if k not in ('link_to', 'meaning')})
                      if name == 'hold' and ('link_to' in args or 'meaning' in args)
                      else self.write_fingerprint({k: v for k, v in args.items() if k != '_panel_edit'})
                      if name == 'trace_mem' and args.get('_panel_edit') is False else None)
            reply, seq, op_id = authority.call(name, args, embedder=embedder, via=via,
                                               if_current=chat_source_guard(self, args.get('_source_versions')),
                                               claim=(op_id, self.write_fingerprint(args), legacy))
            authority.acknowledge(seq, op_id)
        except Exception as exc:
            self.tool_failure(name, exc, getattr(exc, 'operation_id', op_id))
            raise
        if self.runtime_monitor is not None:
            self.runtime_monitor.observe_memory({'code': 'memory_operation_verified', 'operation_id': op_id})
        return reply

    def _brain_read(self, fn, default=None, *, on_error=None):
        if (authority := getattr(self, 'brain_authority', None)) is None:
            return default
        try:
            with BrainRead(authority.db_path) as reader:
                return fn(reader)
        except Exception as exc:
            if on_error is not None:
                on_error(exc)
            return default

    def title_for(self, memory_id):
        return self._brain_read(lambda r: r.title(memory_id))

    def content_for(self, memory_id):
        return self._brain_read(lambda r: r.body(memory_id))

    def _visibility_row(self, reader, memory_id):
        """Read lightweight lifecycle/visibility columns for one memory in a single query."""
        return reader.memories((memory_id,), visibility_only=True).get(memory_id)

    def deleted_for(self, memory_id):
        """True if tombstoned or marked deleted; DB read errors default to False (not proven deleted)."""
        def _check(reader):
            # Check tombstones first so purged records short-circuit without a memories lookup.
            if reader.tombstoned(memory_id):
                return True
            row = self._visibility_row(reader, memory_id)
            if row is None:
                return False
            return bool(row.get('is_deleted') or row.get('is_tombstone'))

        return self._brain_read(_check, default=False)

    def is_archived(self, memory_id):
        """True only when a live record exists in the archive bucket or has type='archived'."""
        def _check(reader):
            row = self._visibility_row(reader, memory_id)
            if row is None:
                return False
            return row.get('type') == 'archived' or row.get('bucket') == 'archive'

        return self._brain_read(_check, default=False)

    def is_hidden(self, memory_id):
        """True when hidden from model recall (missing, tombstoned, deleted, pending delete, archived, or read error)."""
        return not self._brain_read(lambda reader: recall_visible(self._visibility_row(reader, memory_id)), default=False)

    # ---------- Visibility & diagnostics ----------

    def visible(self, candidates):
        with self.mutex:
            return [(k, text) for k, text in candidates if k not in self.native_hidden]

    def _notice_once(self, key, text):
        if (seen := getattr(self._turn_local, 'seen', None)) is None:
            seen = self._turn_local.seen = set()
        if key not in seen:
            seen.add(key)
            self.messages.put(text)

    def refresh_visibility(self, memory_id):
        return memory_id in self._visible_memory_ids((memory_id,))

    def _visible_memory_ids(self, ids, *, failure_stage=None):
        ids = set(ids)
        if not ids:
            return set()
        rows = self._brain_read(lambda r: r.memories(ids, visibility_only=True),
                                on_error=(lambda exc: self.retrieval_failure(failure_stage, exc)) if failure_stage else None)
        return self._visible_rows(ids, rows)

    @contextmanager
    def without_chat_drafts(self, message_ids):
        # Replacement is speculative. Other threads and failed turns keep the committed story.
        events = self.event_memory()
        previous = getattr(self._turn_local, 'omitted', set())
        if events:
            self._turn_local.omitted = previous | events.chat_draft_ids(message_ids)
        try:
            yield
        finally:
            self._turn_local.omitted = previous

    def _visible_rows(self, ids, rows):
        if not ids:
            return set()
        visible = {k for k, row in (rows or {}).items() if recall_visible(row)}
        with self.mutex:
            self.native_hidden.difference_update(visible)
            self.native_hidden.update(ids - visible)
        if rows is None:
            self._notice_once('visibility', 'Memory visibility could not be confirmed; affected memories were withheld this turn.')
        return visible.difference(getattr(self._turn_local, 'omitted', ()))

    def context_visible(self, candidates, *, failure_stage=None):
        visible = self._visible_memory_ids((k for k, _ in candidates), failure_stage=failure_stage)
        return self.visible([(k, body) for k, body in candidates if k in visible])

    @staticmethod
    def _visibility_reason(row):
        if row is None:
            return 'missing'
        if row.get('type') == 'archived':
            return 'archived'
        if row.get('is_tombstone'):
            return 'tombstone'
        return 'deleted' if (row.get('is_deleted') or row.get('delete_pending')) else 'unavailable'

    @staticmethod
    def safe_error_type(exc):
        name = type(exc).__name__
        return name if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', name) else 'UnknownError'

    @staticmethod
    def safe_error_code(exc):
        code = getattr(exc, 'code', None)
        return code if code in {'connection', 'tool', 'unknown', 'timeout', 'closed'} else None

    def tool_failure(self, tool, exc, operation_id=None):
        error_code = self.safe_error_code(exc)
        try:
            self.store.append(self.diagnostics, {
                'time': self.budget.clock(), 'code': 'memory_tool_failed', 'tool': tool,
                'error_type': self.safe_error_type(exc), **({'error_code': error_code} if error_code else {}),
            })
        except Exception:
            pass
        if self.runtime_monitor and tool in {'hold', 'trace_mem', 'recall'}:
            try:
                self.runtime_monitor.observe_memory({
                    'code': 'memory_operation_not_sent' if getattr(exc, 'not_sent', False) is True else 'memory_operation_failed',
                    'tool': tool, 'error_code': error_code or 'unknown', 'operation_id': operation_id,
                })
            except Exception:
                pass

    def retrieval_failure(self, stage, exc):
        error_type, error_code = self.safe_error_type(exc), self.safe_error_code(exc)
        try:
            self.store.append(self.diagnostics, {
                'time': self.budget.clock(), 'code': 'retrieval_failed', 'stage': stage,
                'error_type': error_type, **({'error_code': error_code} if error_code else {}),
            })
        except Exception:
            pass
        self._notice_once(
            'retrieval-failed',
            f'Memory retrieval partly failed at {stage} ({error_type}' + (f'/{error_code}' if error_code else '') + '); '
            + 'unavailable content was not treated as memory. '
            'See memory/_agent/diagnostics.jsonl; it contains no chat content or keys.')

    def embedder(self):
        if getattr(self, '_embedder', None) is None:
            self._embedder = brain_retrieval.QueryEmbedder(self.cfg, self.budget)
        return self._embedder

    def refresh_opening(self):
        self.opening = []
        try:
            self.opening = self._read_opening_rows()
        except Exception as exc:
            self.retrieval_failure('opening', exc)

    def notices(self):
        result = []
        while not self.messages.empty():
            result.append(self.messages.get_nowait())
        return result

    @staticmethod
    def created_id(text):
        if not (match := re.search(r'(?:新建|feel|合并|钉选)→([\w-]+)', text)):
            raise ValueError('memory save not confirmed')
        return match.group(1)

    # ---------- Erasure & slash commands ----------

    def erase(self, memory_id):
        from veil.brain.recent_experiences import erase_experience_drafts
        with write_lock(self.store, self.cfg.id), closing(brain_writer.connect_write(self.brain_authority.db_path)) as conn:
            if not brain_writer.confirm_delete_pending(conn, memory_id):
                return False
            self.native_hidden.add(memory_id)
            erase_experience_drafts(self.store, self.cfg.id, memory_id)
            brain_writer.hard_delete(conn, memory_id, 'erase after confirmed delete')
        self.release_recall((memory_id,))
        if self.reverify_relationship_evidence:
            try:
                self.reverify_relationship_evidence()
            except (OSError, UserError) as exc:
                self.messages.put(f'记忆已删除，关系依据暂时无法复核（{type(exc).__name__}）。')
        return True

    def _retire_legacy_shadow(self):
        relative = f'{self.cfg.id}/memory/_agent/state.jsonl'
        path = self.store.root / relative
        if not path.is_file():
            return
        rows = self.store.read(relative)
        entries = rows[-1].get('state', {}).get('entries', {}) if rows else {}
        if not isinstance(entries, dict):
            raise UserError('无法核对旧记忆删除记录，已保留原文件。')
        erased = 0
        for key, row in entries.items():
            if not isinstance(row, dict) or not row.get('deleted') or row.get('erased'):
                continue
            if row.get('delete_pending'):
                self._mark_delete_retry(key)
            else:
                erased += self.erase(key)
        path.unlink()
        if erased:
            self.messages.put(f'已彻底抹掉 {erased} 条之前删除的记忆。')

    def _mark_delete_retry(self, memory_id):
        with write_lock(self.store, self.cfg.id), closing(brain_writer.connect_write(self.brain_authority.db_path)) as db:
            if brain_writer.confirm_delete_pending(db, memory_id):
                self.native_hidden.add(memory_id)

    def command(self, text):
        if text == '/memory':
            rows = self._brain_read(lambda r: r.panel_entries(limit=20, active_only=True), default=[])
            lines = [f"{it['memory_id']} | {it['time']} | {it['title']}" for it in rows] or ['还没有保存任何记忆。']
            return '\n'.join([*lines, '删除：/delete 编号，再按提示确认。'])
        command, _, key = text.partition(' ')
        if command in ('/forget', '/restore'):
            return '隐藏功能已取消；不想要的记忆请用 /delete 编号 删除。'
        key, confirmed = key.strip(), False
        if command == '/delete' and key.endswith(' 确认'):
            key = key[:-3].strip()
            confirmed = key == self.delete_asked
        if command != '/delete':
            return '没有这个记忆编号；输入 /memory 查看。'
        entry = self._brain_read(lambda r: r.memory(key))
        if not entry or entry.get('is_deleted') or entry.get('is_tombstone'):
            return '没有这个记忆编号；输入 /memory 查看。'
        title = entry.get('title') or entry.get('name') or key
        retry = self._brain_read(lambda r: r.confirmed_delete_pending(key), default=False)
        if not (confirmed or retry):
            self.delete_asked = key
            return f'要删除这条记忆吗：{key} | {title}\n确认请输入：/delete {key} 确认。删除以后不能恢复。'
        self.delete_asked = None
        try:
            self.erase(key)
        except Exception:
            return f'这次没能确认记忆库的删除。请稍后再输入 /delete {key} 查看并重试。'
        self.messages.put(f'🗑 {self.cfg.name} 的记忆已删除：{title[:40]}')
        return f'已删除：{title}。不能恢复。{ERASE_NOTE}'
