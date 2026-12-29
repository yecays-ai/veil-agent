"""Automatic recall selection, delivery receipts and cooldowns for Memory."""

import hashlib
import queue
import random
import re
import sqlite3
import threading
import time
from contextlib import contextmanager

from veil.brain.recall import brain_retrieval, recall_budget
from veil.brain.recall.recall_judge import QUERY_CHARS, JudgeFailed, RecallJudge
from veil.brain.recall.recall_judge import load_settings as judge_settings
from veil.brain.recall.recall_rotation import Cooldown, select_blocks
from veil.brain.recall.recall_rotation import settings as recall_settings
from veil.brain.storage import brain_events
from veil.brain.storage.brain_read import BrainRead, event_bodies, resolved_event_body
from veil.brain.storage.primitives import load_json_dict, recall_visible
from veil.core.agent_types import UserError
from veil.paths import atomic_write_bytes

RECALL_DIAGNOSTICS_KEEP = 200


class RecallLifecycle:
    """Own the read side of a turn, from candidate lookup to delivery and rollback."""

    budgets_recall = True
    SURFACED_LIMIT = 40

    def __init__(self, cfg, store, budget, authority):
        self.cfg, self.store, self.budget, self.brain_authority = cfg, store, budget, authority
        self.diagnostics = f'{cfg.id}/memory/_agent/diagnostics.jsonl'
        self.messages, self._turn_local = queue.Queue(), threading.local()
        self.mutex = threading.RLock()
        self.last_recall_debug = {}
        try:
            self.opening = self._read_opening_rows()
        except Exception as exc:
            raise UserError('开场记忆读取失败，请保留记忆库后重开。') from exc
        self._delivery, self._shown, self._surfaced_versions = None, {}, {}
        self._blocks, self._include_opening = [], True
        self.recall_settings = recall_settings(cfg.memory)
        self.retrieval_settings = brain_retrieval.load_settings((cfg.memory or {}).get('retrieval'))
        self.embedding_model = str((cfg.memory or {}).get('model') or '').strip()
        self.recall_index = brain_retrieval.get_index(authority.db_path, self.retrieval_settings)
        self.association_path = f'{cfg.id}/recall-association.json'
        self.rotation_path = f'{cfg.id}/memory/_agent/recall-rotation.jsonl'
        try:
            saved = store.read(self.rotation_path)
        except Exception:
            saved = []
        self.rotation, self.rng, self.judge = Cooldown(saved[-1] if saved else None), random.Random(), None

    def _read_opening_rows(self):
        with BrainRead(self.brain_authority.db_path) as reader:
            return reader.opening_rows()

    def _brain_read(self, fn, default=None, *, on_error=None):
        try:
            with BrainRead(self.brain_authority.db_path) as reader:
                return fn(reader)
        except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
            if on_error is not None:
                on_error(exc)
            else:
                self.retrieval_failure('brain_read', exc)
            return default

    @property
    def replacing_ids(self):
        return getattr(self._turn_local, 'omitted', frozenset())

    def chat_draft_ids(self, message_ids):
        try:
            with BrainRead(self.brain_authority.db_path) as reader:
                return {mid for _, _, mid, _, _ in brain_events.chat_drafts(reader.connection, message_ids) if mid}
        except (OSError, sqlite3.Error) as exc:
            raise UserError('无法核对旧回复关联的经历，已保留原回复。') from exc

    @contextmanager
    def without_chat_drafts(self, message_ids):
        previous = self.replacing_ids
        self._turn_local.omitted = previous | self.chat_draft_ids(message_ids)
        try:
            yield
        finally:
            self._turn_local.omitted = previous

    def _notice_once(self, key, text):
        if (seen := getattr(self._turn_local, 'seen', None)) is None:
            seen = self._turn_local.seen = set()
        if key not in seen:
            seen.add(key)
            self.messages.put(text)

    def _visible_rows(self, rows):
        omitted = self.replacing_ids
        return {k: row for k, row in rows.items() if k not in omitted and recall_visible(row)}

    def visible_records(self, ids, *, visibility_only=False, with_story=False):
        ids = tuple(dict.fromkeys(ids))
        if not ids:
            return {}

        def load(reader):
            if not with_story:
                return reader.memories(ids, visibility_only=visibility_only)
            reader.connection.execute('BEGIN')
            rows = reader.memories(ids)
            try:
                for key, (event_id, story, extra) in event_bodies(reader.connection, rows).items():
                    eff = resolved_event_body(rows[key]['body'], story, extra, archived=rows[key]['bucket'] == 'archive')
                    rows[key].update(body=eff, story=eff, event_id=event_id)
            except (OSError, sqlite3.Error, UserError) as exc:
                self.retrieval_failure('event_ownership', exc)
            return rows

        rows = self._visible_rows(self._brain_read(load, default={}))
        return {k: rows[k] for k in ids if k in rows and (visibility_only or rows[k]['body'] is not None)}

    @staticmethod
    def _visibility_reason(row):
        if row is None:
            return 'missing'
        if row.get('type') == 'archived' or row.get('bucket') == 'archive':
            return 'archived'
        if row.get('is_tombstone'):
            return 'tombstone'
        return 'deleted' if (row.get('is_deleted') or row.get('delete_pending')) else 'unavailable'

    def _log_failure(self, code, exc, **fields):
        name = type(exc).__name__
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', name):
            name = 'UnknownError'
        error = getattr(exc, 'code', None)
        if error in ('connection', 'tool', 'unknown', 'timeout', 'closed'):
            fields['error_code'] = error
        try:
            self.store.append(self.diagnostics, {'time': self.budget.clock(), 'code': code, 'error_type': name, **fields})
        except Exception:
            pass
        return name, fields.get('error_code')

    def retrieval_failure(self, stage, exc):
        error_type, error_code = self._log_failure('retrieval_failed', exc, stage=stage)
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

    # ---------- Automatic recall candidate pipeline ----------

    def _search(self, query, limit, *, judge=None, vector=None, date_from='', date_to=''):
        # Resolve the client only when the index needs a vector. Never retry a paid request.
        started, fallback = time.monotonic(), {}

        def embed(text):
            try:
                client = self.embedder()
                if judge and isinstance(client, brain_retrieval.QueryEmbedder):
                    return client.embed(text[:QUERY_CHARS], timeout=judge.settings['timeout_seconds'])
                return (getattr(client, 'embed', None) or client)(text) if client is not None else ()
            except Exception as exc:
                self._log_failure('brain_retrieval_fallback', exc)
                fallback.update(degraded='keyword_only', fallback=type(exc).__name__,
                                failed_after_ms=round((time.monotonic() - started) * 1000, 1))
                return ()

        rows, meta = brain_retrieval.search_rows(
            self.brain_authority.db_path, query, limit=limit, embedder=embed, query_vector=vector,
            model=self.embedding_model, settings=self.retrieval_settings,
            date_from=date_from, date_to=date_to)
        return rows, {**meta, **fallback}

    def _find_recall_candidates(self, query, recall_cfg, opening, *, rotate, widen, wake):
        ret_cfg = self.retrieval_settings
        judge = self.judge if (wake or not rotate) and query.strip() else None
        debug = self.last_recall_debug
        vector = None
        if judge:
            vector, debug['judge'] = judge.prepare(query, wake=wake)
        candidate_k = ret_cfg['candidate_k']
        asked = recall_cfg['rotation_candidates'] if widen else max(candidate_k, 3 + brain_retrieval.SEARCH_SPARE_HITS)
        normal = [r['id'] for r in self.search_candidates(query, asked, vector=vector)]
        if vector is None:
            return normal, None
        choice = debug['judge']
        debug['retrieval']['embedding_wait_ms'] = choice['embedding_wait_ms']
        if choice['status'] == 'failed':
            error = choice['detail']
            debug['retrieval'].update(shared_embedding='failed', degraded='keyword_only',
                                      embedding_failure='TimeoutError' if error == 'embedding' else error)
            return normal, None
        debug['retrieval']['embedding'] = 'shared' if vector else 'skipped'

        association_enabled = recall_cfg['association_enabled'] and self._recall_enabled()
        association = list(opening) if association_enabled else []
        if association_enabled and not wake:
            with self.mutex:
                excluded = set(normal).union(opening) | {
                    k for k, turn in self.rotation.last.items() if turn >= self.rotation.turn - 2}
            try:
                sample = self.recall_index.association_candidate(self.rng, excluded)
                association += sample
                debug['association']['sampled'] = sample
            except (OSError, sqlite3.Error, ValueError, ImportError) as exc:
                self.retrieval_failure('natural_association', exc)
        limit = max(3, recall_cfg['rotation_candidates']) if wake else max(candidate_k, judge.settings['ombre_candidates'])
        try:
            extra = judge.vector_candidates(vector, set(normal[:limit]).union(association, self.replacing_ids), choice)
        except JudgeFailed:
            return normal, None
        return normal, dict(association=association, extra=extra, limit=limit, associate=association_enabled)

    def _choose(self, query, recent, normal, cards, wake, *, association, extra, limit, associate):
        choice = self.last_recall_debug['judge']
        direct = [k for k in normal if k in cards]
        associated = [k for k in association if k in cards and k not in direct]
        pool = {k: cards[k] for k in direct[:limit] + associated}
        vectors = [k for k in extra if k in cards and k not in pool]
        choice.update(hybrid_limit=limit + len(associated), hybrid_candidates=len(pool), vector=vectors)
        pool.update((k, cards[k]) for k in vectors)
        try:
            return self.judge.choose(query, pool, choice, wake=wake, recent=recent, associate=associate)
        except JudgeFailed:
            return direct
        except Exception as exc:
            self.retrieval_failure('recall_judge', exc)
            choice.update(status='failed', reason='unexpected', detail=type(exc).__name__)
            return direct

    def search_candidates(self, query, asked, *, vector=None):
        debug = self.last_recall_debug['retrieval'] = {'backend': 'brain'}
        if not self.brain_authority.db_path.is_file():
            debug['failed'] = 'FileNotFoundError'
            return []
        try:
            rows, meta = self._search(query, asked, judge=self.judge, vector=vector)
        except Exception as exc:
            debug['failed'] = type(exc).__name__
            self.last_recall_debug.update(
                failure='breath_search', degraded={'stage': 'retrieval', 'reason': 'search_failed', 'detail': debug['failed']})
            self.retrieval_failure('breath_search', exc)
            return []
        debug.update(meta)
        return rows

    def _recall_cards(self, reader, ids, normal, terms):
        rows = reader.memories(ids)
        try:
            for key, fields in reader.recall_ownership(rows).items():
                rows[key].update(fields)
        except (sqlite3.Error, OSError, ValueError) as exc:
            self.retrieval_failure('event_ownership', exc)
        visible = self._visible_rows(rows)
        debug = self.last_recall_debug
        debug['ombre'] = [k for k in normal if not rows.get(k, {}).get('cold')]
        debug['hidden'] = [{'id': k, 'reason': self._visibility_reason(rows.get(k))}
                           for k in debug['ombre'] if k not in visible]
        cards = {k: row for k, row in visible.items() if not row.get('cold')}
        for row in cards.values():
            # Keep body intact for revision checks even when the revised story supersedes it.
            story = row.get('story') if row.get('primary') else None
            row['display'] = story or row['body'] or ''
            row['matches'] = terms
        return cards

    def _select_cards(self, reader, query, recent, candidates, opening, config, wake):
        normal, options = candidates
        ids = set(normal).union(opening)
        if options:
            ids.update(options['association'], options['extra'])
        terms = brain_retrieval.match_terms(query)
        db = reader.connection
        db.execute('BEGIN')
        version = db.execute('PRAGMA data_version').fetchone()[0] if options else None
        cards = self._recall_cards(reader, ids, normal, terms)
        if options:
            # Release the snapshot during model I/O. Only a concurrent commit invalidates the cards.
            db.commit()
            picked = self._choose(query, recent, normal, cards, wake, **options)
            db.execute('BEGIN')
            if db.execute('PRAGMA data_version').fetchone()[0] != version:
                cards = self._recall_cards(reader, ids, normal, terms)
            normal = picked
        normal = [k for k in normal if k in cards]
        if config['directory'] and normal:
            try:
                chains = reader.experience_links(normal, chains=True)
                if neighbours := set().union(*chains.values()) - ids:
                    cards.update(self._visible_rows(reader.memories(neighbours, visibility_only=True)))
                for key, chain in chains.items():
                    if key in cards:
                        cards[key]['chain'] = chain
            except (sqlite3.Error, OSError, ValueError) as exc:
                self.retrieval_failure('experience_directory', exc)
        return normal, cards

    def context(self, query, *, include_opening=True, recent=None, rotate=False, wake=False, defer=False):
        self._turn_local.seen = set()
        self._shown.clear()
        self._blocks, self._include_opening = [], include_opening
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
        opening = {row['id']: row['title'] for row in self.opening}
        candidates = self._find_recall_candidates(query, recall_cfg, opening, rotate=rotate, widen=widen, wake=wake)
        if not include_opening:
            opening.clear()
        try:
            with BrainRead(self.brain_authority.db_path) as reader:
                normal, cards = self._select_cards(reader, query, recent, candidates, opening, recall_cfg, wake)
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            self.retrieval_failure('recall_visibility', exc)
            normal, cards = [], {}
            self.last_recall_debug.update(ombre=candidates[0], hidden=[{'id': k, 'reason': 'unavailable'} for k in candidates[0]])
        debug = self.last_recall_debug
        choice = debug['judge']
        if choice['status'] == 'failed':
            debug['degraded'] = {'stage': 'judge', 'reason': choice['reason'], 'detail': choice['detail'], 'fallback': 'search_pool'}
        else:
            debug['vector'] = choice.get('vector', [])
        if not recall_cfg['association_enabled']:
            choice = {}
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
        self._blocks, dropped = select_blocks(
            normal, {k: v for k, v in opening.items() if k in cards}, cards, recall_cfg,
            rotation=self.rotation.last, judge=debug['judge'], widen=widen, wake=wake)
        debug['dropped'].extend(dropped)
        return [] if defer else self.finish_recall()

    def finish_recall(self, *, space=None, history_tokens=0, protected_tokens=0, auxiliary_tokens=0,
                      calibration=0.4, request_id='', read_tools=None):
        debug = self.last_recall_debug
        read_tools = {'read_memory': 'read_memory', 'memory_timeline': 'memory_timeline'} if read_tools is None else read_tools
        debug['read_tools'] = list(read_tools.values())
        messages, groups, dropped, plan = recall_budget.assemble(
            self._blocks, self._include_opening, space=space, history_tokens=history_tokens,
            protected_tokens=protected_tokens, auxiliary_tokens=auxiliary_tokens, calibration=calibration, read_tools=read_tools)
        # Keep the exact excerpts and versions attached to each rendered message.
        items = groups.get('opening', []) + groups['recall']
        for name, group in groups.items():
            groups[name] = [it for it in group if not it.get('not_shown')]
        self._shown = {name: (msg, groups[name]) for name, msg in messages.items()}
        opening_items, recall_items = groups.get('opening', []), groups['recall']
        request_id = str(request_id or '')
        receipt = self._delivery
        if not request_id or not receipt or receipt['id'] != request_id:
            receipt = self._delivery = {'id': request_id, 'seen': {}}
        else:
            receipt.pop('attempt', None)
        debug.update(
            request_id=request_id, injected=[it['id'] for it in recall_items], opening=[it['id'] for it in opening_items],
            dropped=[it for it in debug['dropped'] if it['reason'] != 'budget'] + dropped,
            budget_dropped=[it['id'] for it in dropped if it.get('reason') == 'budget'],
            items=[{'id': it['id'], 'source': it.get('source'), 'tokens': it.get('tokens'), 'complete': it.get('complete'),
                    'paragraphs': it.get('paragraphs'), 'not_shown': bool(it.get('not_shown')), 'read_id': it['id'],
                    'event': it.get('event_id') or '', 'story': not it.get('not_shown') and bool(
                        it.get('primary_story') or it.get('related'))} for it in items],
            relevant_recall=[it['id'] for it in recall_items if it.get('kind') in ('search', 'context', 'relevant', 'rotation')],
            lifecycle={'delivered': False, 'rolled_back': False, 'received': list(receipt['seen'])}, budget=plan,
        )
        return list(messages.values())

    # ---------- Recall delivery lifecycle & rotation ----------

    @property
    def last_context_refs(self):
        return list(self.last_context_kinds)

    @property
    def last_context_kinds(self):
        return {it['id']: it['kind'] for _, items in self._shown.values() for it in items}

    @property
    def last_memory_budget(self):
        return self.last_recall_debug.get('budget')

    def without_recalled_notes(self, content, entries):
        return recall_budget.without_recalled_notes(content, entries, (it for _, items in self._shown.values() for it in items))

    def bind_recall_request(self, request_id):
        if self._delivery is not None:
            self._delivery['id'] = self.last_recall_debug['request_id'] = request_id

    def stage_recall_attempt(self, messages, request_id):
        if (receipt := self._delivery) and receipt['id'] == request_id:
            receipt['attempt'] = {it['id']: (it['kind'], it['revision'])
                                  for msg, items in self._shown.values() if any(msg is m for m in messages) for it in items}

    def recall_attempt(self, request_id):
        if (receipt := self._delivery) and receipt['id'] == request_id:
            return list(receipt.get('attempt') or ())

    def receive_recall(self, request_id):
        with self.mutex:
            receipt = self._delivery
            if not receipt or receipt['id'] != request_id:
                return
            seen = receipt['seen']
            for key, (kind, revision) in receipt.pop('attempt', {}).items():
                if key not in seen:
                    seen[key] = (self.rotation.last.get(key), self.surfaced_versions.get(key), revision, kind)
                    if revision is not None:
                        self.mark_surfaced({key: revision})
                    self.rotation.mark((key,))
            self.last_recall_debug['lifecycle'].update(received=list(seen))
            return {k: kind for k, (_, _, _, kind) in seen.items()}

    def release_recall(self, keys):
        with self.mutex:
            remembered = self.rotation.last.keys() & (keys or ())
            for key in remembered:
                self.rotation.forget(key)
        if remembered:
            self._save_rotation()

    def rollback_recall(self, request_id=''):
        with self.mutex:
            receipt = self._delivery
            if not receipt or (request_id and receipt['id'] != request_id) or (not request_id and receipt.get('persisted')):
                return False
            self._delivery = None
            for key, (previous, prior, delivered, _) in receipt['seen'].items():
                if delivered is not None and self.surfaced_versions.get(key) == delivered:
                    if prior is None:
                        self.surfaced_versions.pop(key, None)
                    else:
                        self.surfaced_versions[key] = prior
                if previous is None:
                    self.rotation.forget(key)
                else:
                    self.rotation.last[key] = previous
            self.last_recall_debug['lifecycle'].update(delivered=False, rolled_back=True)
        if receipt.get('persisted') and receipt['seen']:
            self._save_rotation()
        return True

    def confirm_delivery(self, request_id=''):
        with self.mutex:
            receipt = self._delivery
            if not receipt or (request_id and receipt['id'] != request_id) or receipt.get('persisted'):
                return
            receipt['persisted'] = True
            self.last_recall_debug['lifecycle'].update(delivered=True, rolled_back=False)
        if receipt['seen']:
            self._save_rotation()

    def _save_rotation(self):
        try:
            self.store.replace(self.rotation_path, self.rotation.snapshot())
        except Exception as exc:
            self.retrieval_failure('rotation_state', exc)

    @property
    def recall_labels(self):
        return {id(msg): 'memory.opening' if name == 'opening' else 'memory.recalled'
                for name, (msg, _) in self._shown.items()}

    @property
    def surfaced_versions(self):
        isolated = getattr(self._turn_local, 'isolated', None)
        return self._surfaced_versions if isolated is None else isolated

    @surfaced_versions.setter
    def surfaced_versions(self, value):
        self._surfaced_versions = value

    @contextmanager
    def isolated_reads(self, store=None):
        # A background read cannot authorize editing a newer version in the foreground.
        previous = getattr(self._turn_local, 'isolated', None)
        self._turn_local.isolated = {} if store is None else store
        try:
            yield self._turn_local.isolated
        finally:
            if previous is None:
                del self._turn_local.isolated
            else:
                self._turn_local.isolated = previous

    def mark_surfaced(self, revisions):
        """Keep the revision at delivery, even for an excerpt."""
        if (isolated := getattr(self._turn_local, 'isolated', None)) is not None:
            isolated.update(revisions)
            return
        with self.mutex:
            for key, revision in revisions.items():
                self._surfaced_versions.pop(key, None)
                self._surfaced_versions[key] = revision
            while len(self._surfaced_versions) > self.SURFACED_LIMIT:
                self._surfaced_versions.pop(next(iter(self._surfaced_versions)))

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
        self.judge = RecallJudge(cfg, model, settings if settings is not None else judge_settings(raw),
                                 store=self.store, budget=self.budget, embedder=self.embedder,
                                 embedding_model=self.embedding_model, vector_weight=self.retrieval_settings['weight_vector'],
                                 index=self.recall_index)
        if warm:
            self.judge.warm()
        return self.judge
