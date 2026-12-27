"""Automatic recall selection, delivery receipts and cooldowns for Memory."""

import hashlib
import json
import random
import sqlite3
import time
from functools import partial

from veil.brain.recall import brain_retrieval, recall_budget
from veil.brain.recall.recall_judge import JudgeFailed, RecallJudge
from veil.brain.recall.recall_judge import load_settings as judge_settings
from veil.brain.recall.recall_rotation import Cooldown, select_blocks
from veil.brain.recall.recall_rotation import settings as recall_settings
from veil.brain.storage.primitives import (
    is_retired,
    load_json_dict,
    recall_visible,
    story_edited_after_save,
)
from veil.core.agent_types import UserError
from veil.paths import atomic_write_bytes

RECALL_DIAGNOSTICS_KEEP = 200


class RecallLifecycle:
    """Share Memory's mutex, visibility checks and Brain reader throughout the turn."""

    budgets_recall = True
    SURFACED_LIMIT = 40

    def _init_recall(self, cfg, store):
        self._delivery, self.last_context_sources, self.surfaced_ids = None, {}, {}
        self.recall_settings = recall_settings(cfg.memory)
        self.retrieval_settings = brain_retrieval.load_settings((cfg.memory or {}).get('retrieval'))
        self.rotation_path = f'{cfg.id}/memory/_agent/recall-rotation.jsonl'
        try:
            saved = store.read(self.rotation_path)
        except Exception:
            saved = []
        self.rotation, self.rng, self._pending_recall, self.judge = Cooldown(saved[-1] if saved else None), random.Random(), None, None

    # ---------- Automatic recall candidate pipeline ----------

    def _find_recall_candidates(self, query, recent, recall_cfg, *, rotate, widen, wake):
        ret_cfg = getattr(self, 'retrieval_settings', None) or {}
        normal = []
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
                    recent=recent, excluded=cold.union(self.replacing_ids),
                    associate=association_enabled,
                    embedding_wait_expired=(self.last_recall_debug['retrieval'].get('embedding_failure') == 'TimeoutError'))
            except Exception as exc:
                if isinstance(exc, JudgeFailed):
                    failure = {'reason': exc.reason, 'detail': exc.detail}
                else:
                    failure = {'reason': 'unexpected', 'detail': type(exc).__name__}
                    self.retrieval_failure('recall_judge', exc)
                self.last_recall_debug['degraded'] = {'stage': 'judge', **failure, 'fallback': 'pool' if wake else 'search_pool'}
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
        return normal, breath_blocks, prefetched is not None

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

        started = time.monotonic()
        try:
            vector = None
            if prefetched is not None:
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
                # Automatic recall must not fall back to the much longer indexing timeout.
                if isinstance(embedder, brain_retrieval.QueryEmbedder) and (judge := getattr(self, 'judge', None)):
                    embedder = partial(embedder.embed, timeout=judge.settings['timeout_seconds'])
                rows, meta = search(embedder=embedder)
            else:
                rows, meta = search(query_vector=vector)
        except Exception as exc:
            debug.update(fallback=type(exc).__name__, failed_after_ms=round((time.monotonic() - started) * 1000, 1))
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
                                whole=not (bool(event.get('story_pending')) or body.split() != (event.get('story') or '').split()))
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
        pool = [(k, b) for k, b in normal if k in visible]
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
        normal, breath_blocks, judged = self._find_recall_candidates(query, recent, recall_cfg, rotate=rotate, widen=widen, wake=wake)
        opening_candidates = breath_blocks if include_opening else []
        eligible, metas, vectors, chains, ledger, unjudged_pool = self._recall_snapshot(normal, opening_candidates, recall_cfg, unjudged=not judged)
        if unjudged_pool is not None:
            normal = unjudged_pool
        debug = self.last_recall_debug
        # Search hits survive a skipped or failed judge. Only its receipt identifies actual picks.
        choice = debug['judge'] if recall_cfg['association_enabled'] else {}
        status = choice.get('status', 'disabled')
        if status == 'failed':
            mode, reason = 'fallback', 'judge_failed'
        elif choice.get('outcome') == 'no_candidates':
            mode, reason = 'skipped', 'no_candidates'
        elif status in ('chosen', 'empty'):
            mode, reason = 'judge', 'judge_selected' if status == 'chosen' else 'judge_selected_none'
        else:
            mode = reason = status
        debug['association'].update(mode=mode, reason=reason, candidates=choice.get('candidates', 0),
                                    picked=choice.get('picked', []))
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
        read_tools = {'read_memory': 'read_memory', 'memory_timeline': 'memory_timeline'} if read_tools is None else read_tools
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
