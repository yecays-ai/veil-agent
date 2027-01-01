"""Automatic recall selection, delivery receipts for Memory."""

import hashlib
import queue
import random
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

from veil.brain.memory_tool_protocol import ReadPages
from veil.brain.recall import brain_retrieval, recall_budget
from veil.brain.recall.recall_rotation import select_blocks
from veil.brain.recall.recall_rotation import settings as recall_settings
from veil.brain.storage import brain_events
from veil.brain.storage.brain_read import BrainRead, event_bodies, resolved_event_body
from veil.brain.storage.primitives import (
    aware_record_time,
    load_json_dict,
    recall_visible,
)
from veil.core.agent_types import QQ_CHANNEL_TAG, UserError, whisper_payload
from veil.paths import atomic_write_bytes

RECALL_DIAGNOSTICS_KEEP = 200
FOLLOWUP_MAX_GAP = timedelta(hours=6)
_WRAPPED_PREFIX = re.compile(r'^(?:\[\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?\]\s*|\[from [^\]]+\]\s*|\[QQ\]\s*)+')
_SKIP_ORIGINS = frozenset({'approval_receipt', 'tool_receipt', 'private_interaction_notice'})
_PLACEHOLDER_TEXTS = frozenset({'', '[Message recalled]', '[图片]', '[视频]', '[PDF]'})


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
        self.rng = random.Random()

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
                for key, (event_id, story) in event_bodies(reader.connection, rows).items():
                    eff = resolved_event_body(rows[key]['body'], story, archived=rows[key]['bucket'] == 'archive')
                    rows[key].update(body=eff, story=eff, event_id=event_id)
                reader.add_reasons(rows)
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

    def _search(self, query, limit, *, automatic=False, previous='', vector=None, date_from='', date_to='', offset=0):
        # Resolve the client only when the index needs a vector. Never retry a paid request.
        started, fallback = time.monotonic(), {}

        def embed(text):
            try:
                client = self.embedder()
                if automatic and isinstance(client, brain_retrieval.QueryEmbedder):
                    return client.embed(text[:600], timeout=2.5)
                return (getattr(client, 'embed', None) or client)(text) if client is not None else ()
            except Exception as exc:
                self._log_failure('brain_retrieval_fallback', exc)
                fallback.update(degraded='keyword_only', fallback=type(exc).__name__,
                                failed_after_ms=round((time.monotonic() - started) * 1000, 1))
                return ()

        rows, meta = brain_retrieval.search_rows(
            self.brain_authority.db_path, query, limit=limit, embedder=embed, previous=previous, query_vector=vector,
            model=self.embedding_model, settings=self.retrieval_settings,
            date_from=date_from, date_to=date_to, offset=offset)
        return rows, {**meta, **fallback}

    def search_candidates(self, query, asked, *, previous=''):
        debug = self.last_recall_debug['retrieval'] = {'backend': 'brain'}
        if not self.brain_authority.db_path.is_file():
            debug['failed'] = 'FileNotFoundError'
            return []
        try:
            rows, meta = self._search(query, asked, automatic=True, previous=previous)
        except Exception as exc:
            debug['failed'] = type(exc).__name__
            self.last_recall_debug.update(
                failure='breath_search', degraded={'stage': 'retrieval', 'reason': 'search_failed', 'detail': debug['failed']})
            self.retrieval_failure('breath_search', exc)
            return []
        debug.update(meta)
        return rows

    def _select_cards(self, reader, query, normal, opening, extra, config):
        ids = set(normal).union(opening, extra)
        terms = brain_retrieval.match_terms(query)
        reader.connection.execute('BEGIN')
        rows = reader.memories(ids)
        try:
            for key, fields in reader.recall_ownership(rows).items():
                rows[key].update(fields)
            reader.add_reasons(rows)
        except (sqlite3.Error, OSError, ValueError) as exc:
            self.retrieval_failure('event_ownership', exc)
        visible = self._visible_rows(rows)
        debug = self.last_recall_debug
        debug['candidate_ids'] = [k for k in normal if not rows.get(k, {}).get('cold')]
        debug['hidden'] = [
            {'id': k, 'reason': self._visibility_reason(rows.get(k))}
            for k in debug['candidate_ids'] if k not in visible
        ]
        cards = {k: row for k, row in visible.items() if not row.get('cold')}
        for row in cards.values():
            if row.get('primary') and row.get('story'):
                row['body'] = row['story']
            row['matches'] = terms
        normal = [k for k in [*normal, *extra] if k in cards]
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

    @staticmethod
    def _strip_wrapped_user_text(text):
        cleaned = _WRAPPED_PREFIX.sub('', text.strip().removeprefix(QQ_CHANNEL_TAG).strip()).strip()
        return '' if cleaned in _PLACEHOLDER_TEXTS else cleaned

    def _previous_user_text(self, recent):
        now_dt = aware_record_time(self.budget.clock()) if callable(getattr(self.budget, 'clock', None)) else None
        if now_dt is None:
            now_dt = datetime.now().astimezone()
        for row in reversed(recent or ()):
            if (not isinstance(row, dict) or row.get('role') != 'user'
                    or row.get('deleted') or row.get('recalled') or row.get('delivery_rejected')
                    or row.get('virtual_card') or row.get('virtual_card_event') or row.get('private_notice')
                    or row.get('origin') in _SKIP_ORIGINS or row.get('notice_kind') == 'interrupted_wake'):
                continue
            row_dt = aware_record_time(row.get('time'))
            if row_dt is not None and (now_dt - row_dt) > FOLLOWUP_MAX_GAP:
                break
            content = row.get('content')
            if isinstance(content, str):
                if whisper_payload(content) is not None:
                    continue
                text = self._strip_wrapped_user_text(content)
            elif isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str):
                        if whisper_payload(part['text']) is None:
                            cleaned = self._strip_wrapped_user_text(part['text'])
                            if cleaned:
                                parts.append(cleaned)
                text = '\n'.join(parts)
            else:
                continue
            text = text[-600:]
            if text and brain_retrieval.match_terms(text):
                return text
        return ''

    def context(self, query, *, include_opening=True, recent=None, direct_only=False, wake=False, defer=False):
        self._turn_local.seen = set()
        self._shown.clear()
        self._blocks = []
        self._include_opening = include_opening
        self.last_recall_debug = {
            'query_chars': len(query or ''),
            'query_hash': hashlib.sha256((query or '').encode('utf-8')).hexdigest()[:12],
            'candidate_ids': [], 'hidden': [],
            'dropped': [], 'injected': [], 'opening': [], 'budget_dropped': [], 'failure': '',
            'items': [], 'relationship_base': {}, 'relevant_recall': [], 'association': {}, 'retrieval': {},
            'degraded': '', 'lifecycle': {},
        }
        recall_cfg = self.effective_recall_settings()
        opening = {row['id']: row['title'] for row in self.opening} if include_opening else {}
        chat = not wake and not direct_only and bool(query.strip())
        previous = self._previous_user_text(recent) if chat else ''
        candidates = [
            r['id'] for r in self.search_candidates(
                query, self.retrieval_settings['candidate_k'], previous=previous,
            )
        ]
        debug = self.last_recall_debug
        enabled = chat and recall_cfg['association_enabled'] and self._recall_enabled()
        extra = []
        prior = debug['retrieval'].get('previous_candidate')
        prior_used = bool(prior and prior not in candidates and prior not in opening and prior not in self.replacing_ids)
        if prior_used:
            extra = [prior]
        elif enabled:
            try:
                excluded = set(candidates).union(opening, self.replacing_ids)
                extra = self.recall_index.association_candidate(self.rng, excluded)
            except (OSError, sqlite3.Error, ValueError, ImportError) as exc:
                self.retrieval_failure('natural_association', exc)
        debug['association'].update(mode='main_model' if enabled else 'disabled', sampled=[] if prior_used else extra)
        try:
            with BrainRead(self.brain_authority.db_path) as reader:
                normal, cards = self._select_cards(
                    reader, query, candidates, opening, extra, recall_cfg,
                )
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            self.retrieval_failure('recall_visibility', exc)
            normal, cards = [], {}
            debug.update(candidate_ids=candidates, hidden=[{'id': k, 'reason': 'unavailable'} for k in candidates])
        if prior_used and prior in cards:
            cards[prior]['matches'] = brain_retrieval.match_terms(previous)
        self._blocks, dropped = select_blocks(
            normal,
            {k: v for k, v in opening.items() if k in cards},
            cards,
            recall_cfg,
            suggestions=extra,
            followups=extra if (prior_used and debug['retrieval'].get('previous_kind') == 'followup') else (),
            wake=wake,
        )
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
            relevant_recall=[it['id'] for it in recall_items if it.get('kind') in ('search', 'context', 'relevant', 'followup')],
            lifecycle={'delivered': False, 'rolled_back': False, 'received': list(receipt['seen'])}, budget=plan,
        )
        return list(messages.values())

    # ---------- Recall delivery lifecycle ----------

    @property
    def last_context_refs(self):
        return list(self.last_context_kinds)

    @property
    def last_context_kinds(self):
        return {it['id']: it['kind'] for _, items in self._shown.values() for it in items}

    @property
    def last_memory_budget(self):
        return self.last_recall_debug.get('budget')

    def without_recalled_notes(self, content, entries, *, fits=None):
        selected = (it for _, items in self._shown.values() for it in items)
        return recall_budget.without_recalled_notes(content, entries, selected, fits=fits)

    def bind_recall_request(self, request_id):
        if self._delivery is not None:
            self._delivery['id'] = self.last_recall_debug['request_id'] = request_id

    def stage_recall_attempt(self, messages, request_id, experience=None, entries=()):
        if (receipt := self._delivery) and receipt['id'] == request_id:
            attempt = {it['id']: (it['kind'], it['revision'] if it['complete'] else '')
                       for msg, items in self._shown.values() if any(msg is m for m in messages) for it in items}
            if experience and any(m is experience for m in messages):
                lines = set(experience['content'].splitlines())
                for item in entries:
                    if 'revision' in item and item['line'] in lines:
                        key = item['id']
                        kind, revision = attempt.get(key, ('experience', ''))
                        attempt[key] = kind, revision or item['revision']
            receipt['attempt'] = attempt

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
                if key not in seen or revision and not seen[key][1]:
                    prior = seen[key][0] if key in seen else self.surfaced_versions.get(key)
                    self.mark_surfaced({key: revision})
                    seen[key] = (prior, self.surfaced_versions[key], kind)
            self.last_recall_debug['lifecycle'].update(received=list(seen))
            return {k: kind for k, (_, _, kind) in seen.items()}

    def rollback_recall(self, request_id=''):
        with self.mutex:
            receipt = self._delivery
            if not receipt or (request_id and receipt['id'] != request_id) or (not request_id and receipt.get('persisted')):
                return False
            self._delivery = None
            for key, (prior, delivered, _) in receipt['seen'].items():
                if delivered is not None and self.surfaced_versions.get(key) == delivered:
                    if prior is None:
                        self.surfaced_versions.pop(key, None)
                    else:
                        self.surfaced_versions[key] = prior
            self.last_recall_debug['lifecycle'].update(delivered=False, rolled_back=True)
        return True

    def confirm_delivery(self, request_id=''):
        with self.mutex:
            receipt = self._delivery
            if not receipt or (request_id and receipt['id'] != request_id) or receipt.get('persisted'):
                return
            receipt['persisted'] = True
            self.last_recall_debug['lifecycle'].update(delivered=True, rolled_back=False)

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
        """An excerpt identifies a link target; only a complete version permits a rewrite."""
        with self.mutex:
            seen = self.surfaced_versions
            for key, revision in revisions.items():
                prior = seen.pop(key, '')
                seen[key] = revision.add_to(prior) if isinstance(revision, ReadPages) else revision or prior
            if seen is self._surfaced_versions:
                while len(seen) > self.SURFACED_LIMIT:
                    seen.pop(next(iter(seen)))

    # ---------- Recall switches & diagnostics ----------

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
        mode = 'main_model' if recall_enabled and eff['association_enabled'] else 'disabled'
        return {'available': True, 'recall_enabled': recall_enabled, 'enabled': eff['association_enabled'],
                'effective_mode': mode, 'persistence_path': self.association_path}

    def set_association_enabled(self, enabled):
        state = {'association_enabled': bool(enabled)}
        with self.mutex:
            self.store.replace(self.association_path, state)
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
