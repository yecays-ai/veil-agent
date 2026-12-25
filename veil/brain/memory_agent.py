"""Brain memory facade: storage access, unified search, automatic recall, and delivery tracking."""
from __future__ import annotations

import hashlib
import hmac
import json
import queue
import random
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from functools import partial
from pathlib import Path

from veil.brain.consolidation_state import experience_cap, load_experience_settings
from veil.brain.recall import brain_retrieval, recall_budget
from veil.brain.recall.recall_judge import JudgeFailed, RecallJudge, load_settings as judge_settings
from veil.brain.recall.recall_rotation import Cooldown, select_blocks, settings as recall_settings
from veil.brain.storage import brain_writer
from veil.brain.storage.brain_authority import Sidecar, attach_authority, prepare_write_receipts
from veil.brain.storage.brain_lock import write_lock
from veil.brain.storage.brain_migrate import migrate_role
from veil.brain.storage.brain_read import BrainRead
from veil.brain.storage.primitives import is_retired, load_json_dict, recall_visible, story_edited_after_save
from veil.core.agent_types import RequestNotSent, UserError
from veil.paths import atomic_write_bytes

RECALL_DIAGNOSTICS_KEEP = 200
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
        event_id, title = event['event_id'], memory.title_for(memory_id) or 'Event'
    if event_id:
        status = events.revise(event_id, text, title, seen=seen, why=reason, merge_sources=sources,
                               source=source, source_key=source_key)
        return status, event_id, None
    if not sources and seen.strip() == text:
        if title or why:
            text = None  # Metadata-only; the transaction still checks the seen body.
        elif memory.content_for(memory_id) == seen:
            return 'unchanged', None, None
    fields = {'bucket_id': memory_id, 'content': text, 'edit_reason': reason,
              '_seen_bodies': {memory_id: seen, **(sources or {})}, 'archive_raw': archive_raw}
    fields.update((k, v) for k, v in (('title', title), ('why_remembered', why)) if v)
    return 'revised', None, memory.call('trace', fields, via=via)


class Memory:
    budgets_recall = True
    SURFACED_LIMIT = 40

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
        if budget is not None:
            budget.reconcile_unsettled({'ombre-model-estimate', 'embedding-estimate', 'memory-extraction'})
        self.mutex = threading.RLock()
        self._fingerprint_key = prepare_write_receipts(self)
        self.messages, self._turn_notice_local = queue.Queue(), threading.local()
        self._delivery, self.last_context_sources, self.surfaced_ids = None, {}, {}
        self.recall_settings = recall_settings(cfg.memory)
        self.retrieval_settings = brain_retrieval.load_settings((cfg.memory or {}).get('retrieval'))
        self.rotation_path = f'{cfg.id}/memory/_agent/recall-rotation.jsonl'
        try:
            saved = store.read(self.rotation_path)
        except Exception:
            saved = []
        self.rotation, self.rng, self._pending_recall, self.judge = Cooldown(saved[-1] if saved else None), random.Random(), None, None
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
            self.tool_failure('breath_search', exc, None)
            raise

    def call(self, name, args, *, search_rows=False, via=None):
        if name == 'breath_search':
            return self.search(args.get('query') or '', limit=args.get('max_results') or 8,
                               date_from=str(args.get('date_from') or ''), date_to=str(args.get('date_to') or ''), rows=search_rows)
        authority, op_id = self.brain_authority, uuid.uuid4().hex if name in ('hold', 'trace') else None
        try:
            embedder = self.embedder() if name in {'hold', 'trace'} else None
        except (AttributeError, RequestNotSent):
            embedder = None
        try:
            if not op_id:
                return authority.call(name, args, embedder=embedder)
            legacy = (self.write_fingerprint({k: v for k, v in args.items() if k not in ('link_to', 'meaning')})
                      if name == 'hold' and ('link_to' in args or 'meaning' in args)
                      else self.write_fingerprint({k: v for k, v in args.items() if k != '_panel_edit'})
                      if name == 'trace' and args.get('_panel_edit') is False else None)
            reply, seq, op_id = authority.call(name, args, embedder=embedder, via=via,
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
        def _check(reader):
            row = self._visibility_row(reader, memory_id)
            # Fail closed on missing rows or non-visible lifecycle states via the shared recall_visible rule.
            if row is None:
                return True
            return not recall_visible(row)

        return self._brain_read(_check, default=True)

    # ---------- Visibility & diagnostics ----------

    def visible(self, candidates):
        with self.mutex:
            return [(k, text) for k, text in candidates if k not in self.native_hidden]

    def _notice_once(self, key, text):
        if (seen := getattr(self._turn_notice_local, 'seen', None)) is None:
            seen = self._turn_notice_local.seen = set()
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

    def _visible_rows(self, ids, rows):
        if not ids:
            return set()
        visible = {k for k, row in (rows or {}).items() if recall_visible(row)}
        with self.mutex:
            self.native_hidden.difference_update(visible)
            self.native_hidden.update(ids - visible)
        if rows is None:
            self._notice_once('visibility', 'Memory visibility could not be confirmed; affected memories were withheld this turn.')
        return visible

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
        if self.runtime_monitor and tool in {'hold', 'trace', 'breath_search'}:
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

    # ---------- Automatic recall candidate pipeline ----------

    def _find_recall_candidates(self, query, recent, recall_cfg, *, rotate, widen, wake):
        ret_cfg = getattr(self, 'retrieval_settings', None) or {}
        normal, pool = [], []
        judge = self.judge if self.judge is not None and (wake or not rotate and not widen) and query.strip() else None
        prefetched = judge.prefetch(query) if (judge is not None and judge.active()) else None
        prefetched_timeout = (float(judge.settings['timeout_seconds']) + 1.0) if prefetched is not None else None
        association_enabled = recall_cfg.get('association_enabled') and prefetched is not None
        breath_blocks = [(r['id'], brain_retrieval.format_hit(r)) for r in self.opening]
        try:
            candidate_k = int(ret_cfg.get('candidate_k', 8) or 8)
            asked = recall_cfg['rotation_candidates'] if widen else max(candidate_k, 3 + brain_retrieval.SEARCH_SPARE_HITS)
            hits = self.search_candidates(query, asked, prefetched=prefetched, prefetched_timeout=prefetched_timeout)
            normal = [(r['id'], brain_retrieval.format_hit(r)) for r in hits]
        except Exception as exc:
            self.last_recall_debug.update(failure='breath_search', degraded={'stage': 'retrieval', 'error': type(exc).__name__})
            self.retrieval_failure('breath_search', exc)

        if prefetched is not None:
            association = list(breath_blocks) if association_enabled else []
            if association_enabled and not wake:
                with self.mutex:
                    excluded = {k for k, _ in normal + breath_blocks} | {
                        k for k, turn in self.rotation.last.items() if turn >= self.rotation.turn - 2}
                try:
                    index = brain_retrieval.get_index(self.brain_authority.db_path, ret_cfg)
                    sample = index.association_candidate(self.rng, excluded)
                    association += sample
                    self.last_recall_debug['association']['sampled'] = [k for k, _ in sample]
                except (OSError, sqlite3.Error, ValueError, ImportError) as exc:
                    self.retrieval_failure('natural_association', exc)
            pool, cold, visible = self._recall_pool(normal, association)
            breath_blocks = [(k, b) for k, b in breath_blocks if k not in cold]
            normal, seen = pool, {k for k, _ in pool}
            association = [(k, b) for k, b in association if k in visible and k not in cold and k not in seen]
            pool = pool + association
            failure = None
            try:
                judge_limit = (max(3, recall_cfg['rotation_candidates']) if wake
                               else max(int(ret_cfg.get('candidate_k', 8) or 8), int(judge.settings.get('ombre_candidates', 8))))
                normal = judge.choose(
                    query, normal[:judge_limit] + association, prefetched, wake=wake,
                    candidate_limit=judge_limit + len(association),
                    recent=recent, excluded=cold, associate=association_enabled,
                    embedding_wait_expired=(self.last_recall_debug['retrieval'].get('embedding_failure') == 'TimeoutError'))
            except Exception as exc:
                if isinstance(exc, JudgeFailed):
                    failure = {'reason': exc.reason, 'detail': exc.detail}
                else:
                    failure = {'reason': 'unexpected', 'detail': type(exc).__name__}
                    self.retrieval_failure('recall_judge', exc)
                self.last_recall_debug['degraded'] = {'stage': 'judge', **failure, 'fallback': 'pool' if wake else 'today_pool'}
                if wake:
                    normal = list(pool)
            choice = dict(getattr(judge, 'last_choice', {}) or {})
            if failure:
                choice.update(status='failed', picked=[], **failure)
            else:
                self.last_recall_debug['vector'] = list(choice.get('vector') or [])
            if (wait_ms := self.last_recall_debug['retrieval'].get('embedding_wait_ms')) is not None:
                choice['embedding_wait_ms'] = wait_ms
                if isinstance(getattr(judge, 'last_choice', None), dict):
                    judge.last_choice['embedding_wait_ms'] = wait_ms
            self.last_recall_debug['judge'] = choice
        return normal, breath_blocks, pool, prefetched is not None

    def search_candidates(self, query, asked, *, prefetched=None, prefetched_timeout=None):
        if getattr(self, 'last_recall_debug', None) is None:
            self.last_recall_debug = {}
        debug = self.last_recall_debug['retrieval'] = {'backend': 'brain'}
        brain_db = self.store.root / self.cfg.id / 'brain.db'
        if not brain_db.is_file():
            debug['failed'] = 'FileNotFoundError'
            return []
        search = partial(brain_retrieval.search_rows, brain_db, query, limit=asked,
                         settings=getattr(self, 'retrieval_settings', None),
                         model=str((getattr(self.cfg, 'memory', None) or {}).get('model') or '').strip())

        def record_failure(code, exc):
            try:
                self.store.append(self.diagnostics, {'time': self.budget.clock() if self.budget else '',
                                                     'code': code, 'error_type': type(exc).__name__})
            except Exception:
                pass

        try:
            vector = None
            if prefetched is not None:
                started = time.monotonic()
                try:
                    vector = prefetched.result(timeout=prefetched_timeout if prefetched_timeout and prefetched_timeout > 0 else 30)
                except Exception as exc:
                    debug.update(shared_embedding='failed', embedding_failure=type(exc).__name__,
                                 embedding_wait_ms=round((time.monotonic() - started) * 1000, 1))
                    raise
                if vector is not None:
                    debug.update(embedding='shared', embedding_wait_ms=round((time.monotonic() - started) * 1000, 1))
            if vector is None:
                if (embedder := self.embedder()) is None:
                    raise RuntimeError('embedder unavailable')
                rows, meta = search(embedder=embedder)
            else:
                rows, meta = search(query_vector=vector)
        except Exception as exc:
            debug['fallback'] = type(exc).__name__
            if not debug.get('shared_embedding'):
                debug.pop('embedding', None)
                debug.pop('embedding_wait_ms', None)
            record_failure('brain_retrieval_fallback', exc)
            try:
                rows, meta = search()
                debug['degraded'] = 'keyword_only'
            except Exception as error:
                debug.clear()
                debug.update(backend='brain', failed=type(error).__name__)
                record_failure('brain_retrieval_unavailable', error)
                return []
        debug.update(meta)
        return rows

    def experience_candidates(self, keys, *, events):
        if not keys:
            return {}

        def read(reader):
            reader.connection.execute('BEGIN')
            if not (candidates := reader.experience_candidates(keys, events=events)):
                return {}
            chains = reader.experience_links(candidates, chains=True)
            neighbours = reader.memories((k for ch in chains.values() for k in ch[1:]), visibility_only=True)
            offers = {}
            for key, row in candidates.items():
                if not recall_visible(row) or row['locked'] or not (body := row['body']):
                    continue
                try:
                    event = (dict(json.loads(row['event_json'] or '{}'), event_id=row['event_id'],
                                  status=row['event_status'], story=row['event_story']) if row['event_id'] else None)
                except ValueError:
                    continue
                if event and (not isinstance(event, dict) or is_retired(event) or story_edited_after_save(row['lan_edited'], event)):
                    continue
                stages = [{'id': o, 'title': neighbours[o]['title'] or neighbours[o]['name'] or ''}
                          for o in chains[key][1:] if recall_visible(neighbours.get(o))]
                item = {'id': key, 'title': row['title'] or row['name'] or '', 'written': '', 'text': body,
                        'whole': True, 'rewritten_times': row['versions'], 'full_chars': len(body), 'stages': stages[:4]}
                if event:
                    item.update(event_id=event['event_id'], written=event.get('last_saved_at') or '',
                                stage_count=event.get('stage_count'), story_pending=bool(event.get('story_pending')),
                                whole=not (bool(event.get('story_pending')) or body != ' '.join((event.get('story') or '').split())))
                offers[key] = item
            return offers

        return self._brain_read(read, default={}, on_error=lambda exc: self.retrieval_failure('experience_candidates', exc))

    def _candidate_rows(self, reader, ids, *, narratives):
        rows = reader.memories(ids, visibility_only=not narratives)
        try:
            return rows, reader.recall_ownership(ids, narratives=narratives)
        except (sqlite3.Error, OSError, ValueError) as exc:
            self.retrieval_failure('event_ownership', exc)
            return rows, {}

    def _recall_snapshot(self, normal, opening, config, *, unjudged):
        ids = {k for k, _ in normal + opening}

        def read(reader):
            reader.connection.execute('BEGIN')
            rows, ledger = self._candidate_rows(reader, ids, narratives=True)
            chains, vectors = {}, {}
            if config['directory'] and normal:
                try:
                    chains = reader.experience_links((k for k, _ in normal), chains=True)
                except Exception as exc:
                    self.retrieval_failure('experience_directory', exc)
            rows.update(reader.memories(set().union(*chains.values()) - ids, visibility_only=True))
            if config['dedup']:
                try:
                    vectors = reader.all_vectors(k for k, _ in normal if recall_visible(rows.get(k)))
                except (sqlite3.Error, ValueError) as exc:
                    self.retrieval_failure('recall_vectors', exc)
            return ledger, chains, rows, vectors

        ledger, chains, rows, vectors = self._brain_read(read, default=({}, {}, None, {}),
                                                         on_error=lambda exc: self.retrieval_failure('recall_visibility', exc))
        visible, cold = self._visible_rows(ids | set(rows or {}), rows), ledger.get('cold', set())
        pool = self._visible_recall_pool(normal, rows, visible, cold) if unjudged else None
        return visible - cold, {k: rows[k] for k in visible}, vectors, chains, ledger, pool

    def _recall_pool(self, normal, opening):
        candidate_ids = {k for k, _ in normal + opening}

        def read_pool(reader):
            reader.connection.execute('BEGIN')
            return self._candidate_rows(reader, candidate_ids, narratives=False)

        rows, ledger = self._brain_read(read_pool, default=(None, {}),
                                        on_error=lambda exc: self.retrieval_failure('recall_visibility', exc))
        cold, visible = ledger.get('cold', set()), self._visible_rows(candidate_ids, rows)
        return self._visible_recall_pool(normal, rows, visible, cold), cold, visible

    def _visible_recall_pool(self, normal, rows, visible, cold):
        normal = [(k, b) for k, b in normal if k not in cold]
        self.last_recall_debug['ombre'] = [k for k, _ in normal]
        pool = self.visible([(k, b) for k, b in normal if k in visible])
        self.last_recall_debug['hidden'] = [{'id': k, 'reason': (self._visibility_reason(rows.get(k)) if rows is not None else 'unavailable')}
                                            for k, _ in normal if k not in visible]
        return pool

    def context(self, query, *, include_opening=True, recent=None, rotate=False, wake=False, defer=False):
        self._turn_notice_local.seen = set()
        self.last_context_sources.clear()
        self._pending_recall = None
        self.last_recall_debug = {
            'query_chars': len(query or ''), 'query_hash': hashlib.sha256((query or '').encode('utf-8')).hexdigest()[:12],
            'ombre': [], 'hidden': [], 'vector': [], 'judge': {'status': 'skipped', 'candidates': 0, 'picked': []},
            'dropped': [], 'injected': [], 'opening': [], 'budget_dropped': [], 'failure': '',
            'items': [], 'relationship_base': {}, 'relevant_recall': [], 'association': {}, 'retrieval': {},
            'degraded': '', 'lifecycle': {},
        }
        recall_cfg = self.effective_recall_settings()
        widen = (rotate or wake) and recall_cfg['rotation_candidates'] > 3
        with self.mutex:
            self.rotation.turn += 1
        normal, breath_blocks, pool, judged = self._find_recall_candidates(query, recent, recall_cfg, rotate=rotate, widen=widen, wake=wake)
        opening_candidates = breath_blocks if include_opening else []
        eligible, metas, vectors, chains, ledger, unjudged_pool = self._recall_snapshot(normal, opening_candidates, recall_cfg, unjudged=not judged)
        if unjudged_pool is not None:
            pool = normal = unjudged_pool
        debug = self.last_recall_debug
        debug['association'].update(mode='judge', candidates=len(pool), picked=[k for k, _ in normal],
                                reason='judge_selected' if normal else 'judge_selected_none')
        blocks_out, dropped = select_blocks(
            [(k, b) for k, b in normal if k in eligible], [(k, b) for k, b in opening_candidates if k in eligible],
            metas, vectors, ledger, recall_cfg, rotation=self.rotation.last,
            judge_status=debug['judge'].get('status'), widen=widen, wake=wake, chains=chains)
        debug['dropped'].extend(dropped)
        self._pending_recall = {'blocks': blocks_out, 'include_opening': include_opening}
        return [] if defer else self.finish_recall()

    def finish_recall(self, *, space=None, history_tokens=0, protected_tokens=0, auxiliary_tokens=0,
                      calibration=0.4, request_id='', read_tools=None):
        pending = self._pending_recall or {'blocks': [], 'include_opening': True}
        include_opening, debug = pending.get('include_opening', True), self.last_recall_debug
        read_tools = {'memory_read': 'memory_read', 'memory_timeline': 'memory_timeline'} if read_tools is None else read_tools
        debug['read_tools'] = list(read_tools.values())
        messages, opening_items, recall_items, dropped, plan, emit_empty = recall_budget.assemble(
            pending.get('blocks') or [], include_opening, space=space, history_tokens=history_tokens,
            protected_tokens=protected_tokens, auxiliary_tokens=auxiliary_tokens, calibration=calibration, read_tools=read_tools)
        pending['selected'] = opening_items + recall_items
        self.last_context_sources = recall_budget.label_context(messages, opening_items, recall_items, include_opening, emit_empty)
        request_id = str(request_id or '')
        receipt = self._delivery
        if not request_id or not receipt or receipt['id'] != request_id:
            receipt = self._delivery = {'id': request_id, 'seen': {}}
        else:
            receipt.pop('attempt', None)
        debug.update(
            request_id=request_id, injected=[it['id'] for it in recall_items], opening=[it['id'] for it in opening_items],
            dropped=list(debug.get('dropped') or []) + dropped,
            budget_dropped=[it['id'] for it in dropped if it.get('reason') == 'budget'],
            items=[{'id': it['id'], 'source': it.get('source'), 'tokens': it.get('tokens'), 'complete': it.get('complete'),
                    'paragraphs': it.get('paragraphs'), 'not_shown': bool(it.get('not_shown')), 'read_id': it['id'],
                    'event': it.get('event_id') or '', 'story': bool(it.get('event_id'))} for it in opening_items + recall_items],
            relevant_recall=[it['id'] for it in recall_items if it.get('kind') in ('search', 'context', 'relevant', 'rotation')],
            lifecycle={'delivered': False, 'rolled_back': False, 'received': list(receipt['seen'])}, budget=plan,
        )
        return messages

    # ---------- Recall delivery lifecycle & rotation ----------

    @property
    def last_context_refs(self):
        return list(self.last_context_kinds)

    @property
    def last_context_kinds(self):
        return {k: kind for _, items in self.last_context_sources.values() for k, kind in items.items()}

    @property
    def last_memory_budget(self):
        return getattr(self, 'last_recall_debug', {}).get('budget')

    def without_recalled_notes(self, content, entries):
        return recall_budget.without_recalled_notes(content, entries, self._pending_recall)

    def bind_recall_request(self, request_id):
        if self._delivery is not None:
            self._delivery['id'] = self.last_recall_debug['request_id'] = request_id

    def stage_recall_attempt(self, messages, request_id):
        if (receipt := self._delivery) and receipt['id'] == request_id:
            receipt['attempt'] = {k: kind for msg in messages for k, kind in self.last_context_sources.get(id(msg), ('', {}))[1].items()}

    def recall_attempt(self, request_id):
        if (receipt := self._delivery) and receipt['id'] == request_id:
            return list(receipt.get('attempt') or ())

    def receive_recall(self, request_id):
        with self.mutex:
            receipt = self._delivery
            if not receipt or receipt['id'] != request_id:
                return
            seen = receipt['seen']
            for key, kind in receipt.pop('attempt', {}).items():
                if key not in seen:
                    seen[key] = (self.rotation.last.get(key), key not in self.surfaced_ids, kind)
                    self.mark_surfaced((key,))
                    self.rotation.mark((key,))
            self._record_lifecycle(received=list(seen))
            return {k: kind for k, (_, _, kind) in seen.items()}

    def release_recall(self, keys):
        with self.mutex:
            remembered = self.rotation.last.keys() & (keys or ())
            for key in remembered:
                self.rotation.forget(key)
        if remembered:
            self._save_rotation()

    def _record_lifecycle(self, **fields):
        if isinstance(debug := getattr(self, 'last_recall_debug', None), dict) and isinstance(lc := debug.get('lifecycle'), dict):
            lc.update(fields)

    def rollback_recall(self, request_id=''):
        with self.mutex:
            receipt = self._delivery
            if not receipt or (request_id and receipt['id'] != request_id) or (not request_id and receipt.get('persisted')):
                return False
            self._delivery = None
            for key, (previous, fresh, _) in receipt['seen'].items():
                if fresh:
                    self.surfaced_ids.pop(key, None)
                if previous is None:
                    self.rotation.forget(key)
                else:
                    self.rotation.last[key] = previous
            self._record_lifecycle(delivered=False, rolled_back=True)
        if receipt.get('persisted') and receipt['seen']:
            self._save_rotation()
        return True

    def confirm_delivery(self, request_id=''):
        with self.mutex:
            receipt = self._delivery
            if not receipt or (request_id and receipt['id'] != request_id) or receipt.get('persisted'):
                return
            receipt['persisted'] = True
            self._record_lifecycle(delivered=True, rolled_back=False)
        if receipt['seen']:
            self._save_rotation()

    def _save_rotation(self):
        try:
            self.store.replace(self.rotation_path, self.rotation.snapshot())
        except Exception as exc:
            self.retrieval_failure('rotation_state', exc)

    def note_budget_dropped(self, keys, reason='final_trim'):
        gone = [k for k in keys if isinstance(k, str)]
        if isinstance(debug := getattr(self, 'last_recall_debug', None), dict):
            debug['budget_dropped'] = list(dict.fromkeys(list(debug.get('budget_dropped') or []) + gone))
            debug['final_trim'] = reason
        dropped = set(gone)
        if self._pending_recall and 'selected' in self._pending_recall:
            self._pending_recall['selected'] = [it for it in self._pending_recall['selected'] if it['id'] not in dropped]
        self.last_context_sources = {
            msg: (label, {k: kind for k, kind in items.items() if k not in dropped})
            for msg, (label, items) in self.last_context_sources.items()
        }

    def mark_surfaced(self, memory_ids):
        with self.mutex:
            for key in memory_ids:
                if isinstance(key, str) and key:
                    self.surfaced_ids.pop(key, None)
                    self.surfaced_ids[key] = True
            while len(self.surfaced_ids) > self.SURFACED_LIMIT:
                self.surfaced_ids.pop(next(iter(self.surfaced_ids)))

    # ---------- Recall switches, judge & diagnostics ----------

    def _association_switch_path(self):
        return f'{self.cfg.id}/recall-association.json'

    def effective_recall_settings(self):
        base = dict(self.recall_settings)
        data = load_json_dict(self.store.root / self._association_switch_path())
        if data and type(data.get('association_enabled')) is bool:
            base['association_enabled'] = data['association_enabled']
        return base

    def association_status(self):
        eff = self.effective_recall_settings()
        mem_cfg = getattr(getattr(self, 'cfg', None), 'memory', None) or {}
        raw_recall = mem_cfg.get('recall') if isinstance(mem_cfg.get('recall'), dict) else {}
        recall_enabled = bool(mem_cfg.get('enabled', True)) and raw_recall.get('enabled') is not False and eff.get('enabled') is not False
        enabled = bool(recall_enabled and eff.get('association_enabled', True))
        return {'available': True, 'recall_enabled': recall_enabled, 'enabled': bool(eff.get('association_enabled', True)),
                'effective_mode': 'judge' if enabled else 'disabled', 'persistence_path': self._association_switch_path()}

    def set_association_enabled(self, enabled):
        state = {'association_enabled': bool(enabled)}
        with self.mutex:
            self.store.replace(self._association_switch_path(), state)
            self.recall_settings.update(state)
        return self.association_status()

    def save_recall_debug(self, request_id):
        debug = getattr(self, 'last_recall_debug', None)
        if not request_id or not isinstance(debug, dict) or debug.get('request_id') != request_id:
            return
        name = f'{self.cfg.id}/recall-diagnostics.jsonl'
        try:
            self.store.append(name, {'time': self.budget.clock(), **debug})
            path = self.store.root / name
            with self.store.mutex:
                lines = path.read_bytes().splitlines(keepends=True)
                if len(lines) > RECALL_DIAGNOSTICS_KEEP + RECALL_DIAGNOSTICS_KEEP // 5:
                    atomic_write_bytes(path, b''.join(lines[-RECALL_DIAGNOSTICS_KEEP:]))
        except (OSError, UserError):
            pass

    def attach_recall_judge(self, cfg, model, settings=None, warm=False):
        if self.judge is not None:
            self.judge.close()
        raw = (self.cfg.memory or {}).get('recall_judge')
        self.judge = RecallJudge(self, cfg, model, settings if settings is not None else judge_settings(raw))
        if warm:
            self.judge.warm()
        return self.judge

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
        with self.mutex:
            self.rotation.forget(memory_id)
        self._save_rotation()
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
