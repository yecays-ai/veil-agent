"""Automatic recall selection, delivery receipts and cooldowns for Memory."""

import hashlib
import json
import random
import sqlite3
import time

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


def search_brain(memory, db_path, query, limit, *, judge=None, vector=None, date_from='', date_to=''):
    # Resolve the client only when the index needs a vector. Never retry a paid request.
    started, fallback = time.monotonic(), {}

    def embed(text):
        try:
            if judge:
                return judge.embed_query(text)
            client = memory.embedder()
            return (getattr(client, 'embed', None) or client)(text) if client is not None else ()
        except Exception as exc:
            memory._log_failure('brain_retrieval_fallback', exc)
            fallback.update(degraded='keyword_only', fallback=type(exc).__name__,
                            failed_after_ms=round((time.monotonic() - started) * 1000, 1))
            return ()

    rows, meta = brain_retrieval.search_rows(
        db_path, query, limit=limit, embedder=embed, query_vector=vector,
        model=str((memory.cfg.memory or {}).get('model') or '').strip(), settings=memory.retrieval_settings,
        date_from=date_from, date_to=date_to)
    return rows, {**meta, **fallback}


class RecallLifecycle:
    """Share Memory's mutex, visibility checks and Brain reader throughout the turn."""

    budgets_recall = True
    SURFACED_LIMIT = 40

    def _init_recall(self, cfg, store):
        self._delivery, self.last_context_sources, self.surfaced_bodies = None, {}, {}
        self.recall_settings = recall_settings(cfg.memory)
        self.retrieval_settings = brain_retrieval.load_settings((cfg.memory or {}).get('retrieval'))
        self.association_path = f'{cfg.id}/recall-association.json'
        self.rotation_path = f'{cfg.id}/memory/_agent/recall-rotation.jsonl'
        try:
            saved = store.read(self.rotation_path)
        except Exception:
            saved = []
        self.rotation, self.rng, self._pending_recall, self.judge = Cooldown(saved[-1] if saved else None), random.Random(), None, None

    # ---------- Automatic recall candidate pipeline ----------

    def _find_recall_candidates(self, query, recent, recall_cfg, *, rotate, widen, wake):
        ret_cfg = self.retrieval_settings
        normal = []
        judge = self.judge if (wake or not rotate) and query.strip() else None
        vector = None
        debug = self.last_recall_debug
        if judge and judge.active():
            try:
                vector = judge.prepare(query, wake=wake)
            except JudgeFailed as exc:
                vector = ()
                debug['judge'] = judge.last_choice
                debug['degraded'] = {'stage': 'judge', 'reason': exc.reason, 'detail': exc.detail, 'fallback': 'search_pool'}
        elif judge and judge.breaker_open():
            debug['judge']['reason'] = 'breaker_open'
        breath_blocks = [(r['id'], brain_retrieval.format_hit(r)) for r in self.opening]
        candidate_k = int(ret_cfg.get('candidate_k', 8) or 8)
        try:
            asked = recall_cfg['rotation_candidates'] if widen else max(candidate_k, 3 + brain_retrieval.SEARCH_SPARE_HITS)
            hits = self.search_candidates(query, asked, vector=vector)
            normal = [(r['id'], brain_retrieval.format_hit(r)) for r in hits]
        except Exception as exc:
            debug.update(failure='breath_search', degraded={'stage': 'retrieval', 'error': type(exc).__name__})
            self.retrieval_failure('breath_search', exc)

        if vector is None:
            return normal, breath_blocks, False
        debug['retrieval']['embedding_wait_ms'] = judge.last_choice['embedding_wait_ms']
        if debug['judge']['status'] == 'failed':
            error = debug['judge']['detail']
            debug['retrieval'].update(shared_embedding='failed', degraded='keyword_only',
                                      embedding_failure='TimeoutError' if error == 'embedding' else error)
            return normal, breath_blocks, False
        debug['retrieval']['embedding'] = 'shared' if vector else 'skipped'

        association_enabled = recall_cfg['association_enabled'] and self._recall_enabled()
        association = list(breath_blocks) if association_enabled else []
        if association_enabled and not wake:
            with self.mutex:
                excluded = {k for k, _ in normal + breath_blocks} | {
                    k for k, turn in self.rotation.last.items() if turn >= self.rotation.turn - 2}
            try:
                index = brain_retrieval.get_index(self.brain_authority.db_path, ret_cfg)
                sample = index.association_candidate(self.rng, excluded)
                association += sample
                debug['association']['sampled'] = [k for k, _ in sample]
            except (OSError, sqlite3.Error, ValueError, ImportError) as exc:
                self.retrieval_failure('natural_association', exc)
        normal, association, _, _, _, ledger = self._recall_snapshot(normal, association)
        cold = ledger.get('cold', set())
        breath_blocks = [(k, b) for k, b in breath_blocks if k not in cold]
        seen = {k for k, _ in normal}
        association = [item for item in association if item[0] not in seen]
        try:
            judge_limit = (max(3, recall_cfg['rotation_candidates']) if wake
                           else max(candidate_k, judge.settings['ombre_candidates']))
            normal = judge.choose(
                query, normal[:judge_limit] + association, vector, wake=wake,
                candidate_limit=judge_limit + len(association),
                recent=recent, excluded=cold.union(self.replacing_ids),
                associate=association_enabled)
        except JudgeFailed:
            pass  # The judge has recorded its failure. The visible direct hits remain available.
        except Exception as exc:
            self.retrieval_failure('recall_judge', exc)
            judge.last_choice.update(status='failed', reason='unexpected', detail=type(exc).__name__, picked=[])
        choice = debug['judge'] = dict(judge.last_choice)
        if choice['status'] == 'failed':
            debug['degraded'] = {'stage': 'judge', 'reason': choice['reason'], 'detail': choice['detail'], 'fallback': 'search_pool'}
        else:
            debug['vector'] = choice.get('vector', [])
        return normal, breath_blocks, True

    def search_candidates(self, query, asked, *, vector=None):
        if getattr(self, 'last_recall_debug', None) is None:
            self.last_recall_debug = {}
        debug = self.last_recall_debug['retrieval'] = {'backend': 'brain'}
        brain_db = self.store.root / self.cfg.id / 'brain.db'
        if not brain_db.is_file():
            debug['failed'] = 'FileNotFoundError'
            return []
        try:
            rows, meta = search_brain(self, brain_db, query, asked, judge=getattr(self, 'judge', None), vector=vector)
        except Exception as exc:
            debug['failed'] = type(exc).__name__
            self._log_failure('brain_retrieval_unavailable', exc)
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

    def _recall_snapshot(self, normal, opening, config=None, *, judged=False):
        ids = {k for k, _ in normal + opening}

        def read(reader):
            reader.connection.execute('BEGIN')
            rows = reader.memories(ids, visibility_only=config is None)
            try:
                ledger = reader.recall_ownership(ids, narratives=config is not None)
            except (sqlite3.Error, OSError, ValueError) as exc:
                self.retrieval_failure('event_ownership', exc)
                ledger = {}
            chains, vectors = {}, {}
            if config is None:
                return ledger, chains, rows, vectors
            if config['directory'] and normal:
                try:
                    chains = reader.experience_links((k for k, _ in normal), chains=True)
                except Exception as exc:
                    self.retrieval_failure('experience_directory', exc)
                if neighbours := set().union(*chains.values()) - ids:
                    rows.update(reader.memories(neighbours, visibility_only=True))
            if config['dedup']:
                try:
                    vectors = reader.all_vectors(k for k, _ in normal if recall_visible(rows.get(k)))
                except (sqlite3.Error, ValueError) as exc:
                    self.retrieval_failure('recall_vectors', exc)
            return ledger, chains, rows, vectors

        ledger, chains, rows, vectors = self._brain_read(read, default=({}, {}, None, {}),
                                                         on_error=lambda exc: self.retrieval_failure('recall_visibility', exc))
        visible, cold = self._visible_rows(ids, rows), ledger.get('cold', set())
        if not judged:
            debug = self.last_recall_debug
            debug['ombre'] = [k for k, _ in normal if k not in cold]
            debug['hidden'] = [
                {'id': k, 'reason': self._visibility_reason(rows.get(k)) if rows is not None else 'unavailable'}
                for k in debug['ombre'] if k not in visible
            ]
        eligible = visible - cold
        return ([item for item in normal if item[0] in eligible], [item for item in opening if item[0] in eligible],
                {k: rows[k] for k in visible}, vectors, chains, ledger)

    def context(self, query, *, include_opening=True, recent=None, rotate=False, wake=False, defer=False):
        self._turn_local.seen = set()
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
        normal, opening, metas, vectors, chains, ledger = self._recall_snapshot(
            normal, breath_blocks if include_opening else [], recall_cfg, judged=judged)
        debug = self.last_recall_debug
        choice = debug['judge'] if recall_cfg['association_enabled'] else {}
        status = choice.get('status', 'disabled')
        if choice.get('outcome') == 'no_candidates':
            status = 'no_candidates'
        mode, reason = {
            'failed': ('fallback', 'judge_failed'),
            'no_candidates': ('skipped', 'no_candidates'),
            'chosen': ('judge', 'judge_selected'),
            'empty': ('judge', 'judge_selected_none'),
        }.get(status, (status, status))
        debug['association'].update(mode=mode, reason=reason, candidates=choice.get('candidates', 0),
                                    picked=choice.get('picked', []))
        blocks_out, dropped = select_blocks(
            normal, opening, metas, vectors, ledger, recall_cfg, rotation=self.rotation.last,
            judge_status=debug['judge']['status'], widen=widen, wake=wake, chains=chains,
            paused=debug['judge'].get('reason') == 'breaker_open')
        debug['dropped'].extend(dropped)
        self._pending_recall = {'blocks': blocks_out, 'include_opening': include_opening,
                                'bodies': {b['id']: metas[b['id']]['body'] for b in blocks_out}}
        return [] if defer else self.finish_recall()

    def finish_recall(self, *, space=None, history_tokens=0, protected_tokens=0, auxiliary_tokens=0,
                      calibration=0.4, request_id='', read_tools=None):
        pending = self._pending_recall or {'blocks': [], 'include_opening': True}
        include_opening, debug = pending.get('include_opening', True), self.last_recall_debug
        read_tools = {'read_memory': 'read_memory', 'memory_timeline': 'memory_timeline'} if read_tools is None else read_tools
        debug['read_tools'] = list(read_tools.values())
        messages, opening_items, recall_items, dropped, plan, self.last_context_sources = recall_budget.assemble(
            pending.get('blocks') or [], include_opening, space=space, history_tokens=history_tokens,
            protected_tokens=protected_tokens, auxiliary_tokens=auxiliary_tokens, calibration=calibration, read_tools=read_tools)
        pending['selected'] = opening_items + recall_items
        request_id = str(request_id or '')
        receipt = self._delivery
        if not request_id or not receipt or receipt['id'] != request_id:
            receipt = self._delivery = {'id': request_id, 'seen': {}}
        else:
            receipt.pop('attempt', None)
        receipt['bodies'] = pending.get('bodies', {})
        debug.update(
            request_id=request_id, injected=[it['id'] for it in recall_items], opening=[it['id'] for it in opening_items],
            dropped=list(debug.get('dropped') or []) + dropped,
            budget_dropped=[it['id'] for it in dropped if it.get('reason') == 'budget'],
            items=[{'id': it['id'], 'source': it.get('source'), 'tokens': it.get('tokens'), 'complete': it.get('complete'),
                    'paragraphs': it.get('paragraphs'), 'not_shown': bool(it.get('not_shown')), 'read_id': it['id'],
                    'event': it.get('event_id') or '', 'story': bool(it.get('event_id'))} for it in pending['selected']],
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
                    body = receipt['bodies'].get(key)
                    seen[key] = (self.rotation.last.get(key), self.surfaced_bodies.get(key), body, kind)
                    if body is not None:
                        self.mark_surfaced({key: body})
                    self.rotation.mark((key,))
            self._record_lifecycle(received=list(seen))
            return {k: kind for k, (_, _, _, kind) in seen.items()}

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
            for key, (previous, body, delivered, _) in receipt['seen'].items():
                if delivered is not None and self.surfaced_bodies.get(key) == delivered:
                    if body is None:
                        self.surfaced_bodies.pop(key, None)
                    else:
                        self.surfaced_bodies[key] = body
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

    def mark_surfaced(self, bodies):
        """Keep the original projection for the write transaction, even for an excerpt."""
        with self.mutex:
            for key, body in bodies.items():
                self.surfaced_bodies.pop(key, None)
                self.surfaced_bodies[key] = body
            while len(self.surfaced_bodies) > self.SURFACED_LIMIT:
                self.surfaced_bodies.pop(next(iter(self.surfaced_bodies)))

    # ---------- Recall switches, judge & diagnostics ----------

    def effective_recall_settings(self):
        base = dict(self.recall_settings)
        data = load_json_dict(self.store.root / self.association_path)
        if data and type(data.get('association_enabled')) is bool:
            base['association_enabled'] = data['association_enabled']
        return base

    def _recall_enabled(self):
        cfg = self.cfg.memory or {}
        raw = cfg.get('recall')
        return bool(cfg.get('enabled', True)) and not (isinstance(raw, dict) and raw.get('enabled') is False)

    def association_status(self):
        eff = self.effective_recall_settings()
        recall_enabled = self._recall_enabled()
        enabled = recall_enabled and eff['association_enabled'] and self.judge and self.judge.active()
        return {'available': True, 'recall_enabled': recall_enabled, 'enabled': eff['association_enabled'],
                'effective_mode': 'judge' if enabled else 'disabled', 'persistence_path': self.association_path}

    def set_association_enabled(self, enabled):
        state = {'association_enabled': bool(enabled)}
        with self.mutex:
            self.store.replace(self.association_path, state)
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
