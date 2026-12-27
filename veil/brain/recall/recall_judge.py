"""Relevance judge for automatic recall.

Chooses which candidates directly bear on the message, best first, or none (never writes/edits).
An explicit empty list means no memory this turn; only technical failures fall back to the pool.
"""
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from decimal import Decimal
import hashlib
import json
import logging
import threading
import time

from openai import APITimeoutError

from veil import prompts
from veil.brain.recall.brain_retrieval import QueryEmbedder, RecallVector, get_index, load_settings as load_retrieval_settings
from veil.brain.storage.primitives import load_json_dict
from veil.core.agent_types import RequestNotSent, character_name, identity_text, user_name
from veil.core.model_client import CONNECTION_WARM_TIMEOUT_SECONDS
from veil.core.model_settings import request_config

COST_CATEGORY = 'recall_judge'
COST_ACCOUNTING = 'recall-judge'
MAX_OUTPUT_TOKENS = 200
QUERY_CHARS = 600
CARD_CHARS = 300
DEFAULTS = {'enabled': True, 'timeout_seconds': 2.5, 'ombre_candidates': 8, 'vector_candidates': 8,
            'breaker_failures': 3, 'breaker_seconds': 300}
KEEPALIVE_PING_SECONDS = 40.0
KEEPALIVE_WINDOW_SECONDS = 600.0


def format_recent_context(recent, *, max_turns=2, user_clip=140, assistant_clip=100, cfg=None):
    rows, users = [], 0
    for item in reversed(list(recent or [])):
        if not isinstance(item, dict) or item.get('role') not in ('user', 'assistant'):
            continue
        if not (cleaned := ' '.join(str(item.get('content') or '').split())):
            continue
        if item['role'] == 'user':
            rows.append((user_name(cfg), cleaned[:user_clip]))
            users += 1
            if users >= max_turns:
                break
        else:
            rows.append((character_name(cfg), cleaned[:assistant_clip]))
    return '\n'.join(f'{s}: {l}' for s, l in reversed(rows))


def load_settings(raw):
    settings, raw = dict(DEFAULTS), raw if isinstance(raw, dict) else {}
    if type(raw.get('enabled')) is bool:
        settings['enabled'] = raw['enabled']
    if type(t := raw.get('timeout_seconds')) in (int, float) and 0.5 <= t <= 10:
        settings['timeout_seconds'] = float(t)
    for k, lo, hi in (('ombre_candidates', 0, 24), ('vector_candidates', 0, 16), ('breaker_failures', 1, 20), ('breaker_seconds', 5, 3600)):
        if type(v := raw.get(k)) is int and lo <= v <= hi:
            settings[k] = v
    return settings


class JudgeFailed(Exception):
    def __init__(self, reason, detail=''):
        super().__init__(f'{reason}: {detail}' if detail else reason)
        self.reason, self.detail = reason, detail


def card_text(row):
    if not row:
        return ''
    title = row.get('title') or row.get('name') or ''
    try:
        tags = json.loads(row.get('tags_json') or '[]')
    except (TypeError, ValueError):
        tags = []
    tags = tags if isinstance(tags, list) else []
    plain = ' '.join((row.get('body') or '').split())
    tail = plain[-130:]
    opening = '…opening: ' + plain[:90] if plain else ''
    closing = ('…ending: ' + tail)[:130] if len(tail) > 24 and tail not in plain[:150] else ''
    parts = (title[:60], opening, closing, ' '.join(t for t in tags if isinstance(t, str))[:30])
    return ' | '.join(p for p in parts if p)[:CARD_CHARS]


def labels_for(count):
    return [chr(65 + i) if i < 26 else f'{chr(65 + (i - 26) % 26)}{(i - 26) // 26 + 2}' for i in range(max(0, int(count)))]


def parse_choice(text, letters, max_picks=None):
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise JudgeFailed('bad_json') from exc
    ids = data.get('ids') if isinstance(data, dict) else None
    if not isinstance(ids, list) or any(not isinstance(it, str) for it in ids):
        raise JudgeFailed('bad_format')
    picked = [letters[it] for it in dict.fromkeys(ids) if it in letters]
    if max_picks is not None:
        picked = picked[:max_picks]
    if ids and not picked:
        raise JudgeFailed('bad_format', 'none of the letters was offered')
    return picked


def _not_sent_detail(exc):
    msg = str(exc or '')
    for needle, code in (('未能建立', 'connect_failed'), ('正在更新', 'settings_updating'), ('保存未完成', 'settings_updating'),
                         ('已停止', 'stopped'), ('Stopped', 'stopped'),
                         ('API Key', 'missing_key'), ('可用的 API 模型', 'model_unconfigured')):
        if needle in msg:
            return f'RequestNotSent:{code}'
    return 'RequestNotSent'


class RecallJudge:
    def __init__(self, memory, cfg, model, settings):
        self.memory, self.cfg, self.model, self.settings = memory, cfg, model, settings
        self.switch_path, self.clock = f'{memory.cfg.id}/recall-judge.json', time.monotonic
        self.failures, self.open_until, self.last = 0, 0.0, None
        self.last_choice = {'status': 'skipped', 'candidates': 0, 'picked': [], 'vector': []}
        self._embedder, self._lock = None, threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='recall-judge')
        self._last_turn, self._keeper, self._warming = 0.0, None, None
        self._keeper_stop, self._keeper_lock = threading.Event(), threading.Lock()

    def enabled(self):
        state = load_json_dict(self.memory.store.root / self.switch_path)
        return state['enabled'] if state and type(state.get('enabled')) is bool else bool(self.settings['enabled'])

    def set_enabled(self, enabled):
        self.memory.store.replace(self.switch_path, {'enabled': bool(enabled)})
        if enabled:
            with self._lock:
                self.failures, self.open_until = 0, 0.0
        return self.enabled()

    def breaker_open(self):
        return self.clock() < self.open_until

    def active(self):
        return bool(self.enabled() and self.model is not None and not self.breaker_open())

    def close(self):
        with self._keeper_lock:
            self._keeper_stop.set()
            threads = (self._keeper, self._warming)
        for thread in threads:
            if thread is not None and thread.is_alive():
                thread.join(timeout=1.0)
        self._pool.shutdown(wait=False)

    def make_embedder(self):
        return QueryEmbedder(self.memory.cfg, self.memory.budget, timeout=self.settings['timeout_seconds'])

    def _embedding_client(self):
        with self._lock:
            if self._embedder is None:
                self._embedder = self.make_embedder()
            return self._embedder

    def _embed(self, text):
        vec = self._embedding_client().embed(text[:QUERY_CHARS])
        return RecallVector(vec) if vec else vec

    def warm(self):
        def prewarm():
            try:
                self._embedding_client().ping()
            except Exception:
                pass
        self._pool.submit(prewarm)
        self._pool.submit(self._refresh_index)
        self._warm_model_async()

    def _submit(self, fn, arg):
        activity = self.memory.budget.background_activity(self.memory.cfg.id)
        return self._pool.submit(activity(fn), arg)

    def prefetch(self, query):
        self._touch_connections()
        try:
            future = self._submit(self._embed, query)
        except RuntimeError:
            future = Future()
            future.set_exception(JudgeFailed('closed'))
            return future
        self._warm_model_async()
        self._refresh_index()
        return future

    def _refresh_index(self):
        try:
            if (index := self._index()) is not None:
                index.refresh()
        except Exception as exc:
            logging.getLogger(__name__).warning('Recall index refresh failed (%s)', type(exc).__name__)

    def _touch_connections(self):
        with self._keeper_lock:
            if self._keeper_stop.is_set():
                return
            self._last_turn = self.clock()
            if self._keeper is not None and self._keeper.is_alive():
                return
            self._keeper = threading.Thread(target=self._keep_connections, name='recall-keepalive', daemon=True)
            self._keeper.start()

    def _keep_connections(self):
        try:
            while not self._keeper_stop.is_set():
                if not self.active():
                    return
                remaining = KEEPALIVE_WINDOW_SECONDS - (self.clock() - self._last_turn)
                if remaining <= 0:
                    with self._keeper_lock:
                        if self.clock() - self._last_turn <= KEEPALIVE_WINDOW_SECONDS:
                            continue
                        self._keeper = None
                        return
                if self._keeper_stop.wait(min(KEEPALIVE_PING_SECONDS, remaining)):
                    return
                if self.clock() - self._last_turn <= KEEPALIVE_WINDOW_SECONDS and self.active():
                    self._ping_connections()
        finally:
            with self._keeper_lock:
                if self._keeper is threading.current_thread():
                    self._keeper = None

    def _ping_connections(self):
        if callable(ping := getattr(self._embedder, 'ping', None)):
            try:
                ping()
            except Exception:
                pass
        self._warm_model()

    def _warm_model_async(self):
        with self._keeper_lock:
            if self._keeper_stop.is_set() or (self._warming is not None and self._warming.is_alive()):
                return
            self._warming = threading.Thread(target=self._warm_model, name='recall-warm', daemon=True)
            self._warming.start()

    def _warm_model(self):
        if not callable(factory := getattr(self.model, 'provider_client', None)):
            return
        try:
            provider = (request_config(self.cfg, 'background', MAX_OUTPUT_TOKENS, ceiling=True).provider
                        if getattr(self.cfg, 'models', None) is not None else self.cfg.provider)
            factory(provider).models.list(timeout=CONNECTION_WARM_TIMEOUT_SECONDS)
        except Exception:
            pass

    def _index(self):
        if (authority := getattr(self.memory, 'brain_authority', None)) is None:
            return None
        settings = load_retrieval_settings((getattr(getattr(self.memory, 'cfg', None), 'memory', {}) or {}).get('retrieval'))
        return get_index(authority.db_path, settings)

    def _vector_candidates(self, query_vector, taken):
        self._vector_note = {'skipped_dim': 0, 'skipped_model': False}
        if (index := self._index()) is None:
            return []
        current_model = str((getattr(self.memory, 'cfg', None) and getattr(self.memory.cfg, 'memory', {}) or {}).get('model') or '').strip()
        return index.vector_candidates(query_vector, model=current_model, limit=self.settings['vector_candidates'],
                                       excluded=taken, diagnostics=self._vector_note)

    def _ask(self, messages):
        cfg = request_config(self.cfg, 'background', MAX_OUTPUT_TOKENS, ceiling=True)
        output, pt, ct, cached = self.memory.budget.request_model(
            cfg, self.model, messages, role='background', accounting=COST_ACCOUNTING, category=COST_CATEGORY,
            json_output=True, thinking='prefer_disabled', request_timeout=self.settings['timeout_seconds'])
        cached = getattr(cached, 'tokens', cached)
        return output, {k: (int(v or 0) if type(v) is int else 0)
                        for k, v in (('prompt_tokens', pt), ('completion_tokens', ct), ('cached_tokens', cached))}

    def choose(self, query, pool, prefetched, *, wake=False, max_picks=None, candidate_limit=None,
               recent=None, excluded=(), associate=False, embedding_wait_expired=False):
        started = self.clock()
        embed_deadline = started + self.settings['timeout_seconds'] + 0.5
        timings, candidates, picked = {'embedding_seconds': 0.0, 'model_seconds': 0.0}, [], []
        self._vector_note = {}
        eff_limit = self.settings['ombre_candidates'] if candidate_limit is None else candidate_limit
        self.last_choice = {'status': 'running', 'candidates': 0, 'picked': [], 'vector': [],
                            'context_mode': 'wake' if wake else 'chat', 'hybrid_limit': eff_limit,
                            'vector_limit': self.settings['vector_candidates'], **timings}
        try:
            pool = list(pool)[:eff_limit]
            try:
                already_done = prefetched.done()
                wait = 0 if embedding_wait_expired else max(0.05, embed_deadline - self.clock())
                query_vector = prefetched.result(timeout=wait)
                if not already_done:
                    timings['embedding_seconds'] = round(self.clock() - started, 3)
            except (FutureTimeout, APITimeoutError) as exc:
                timings['embedding_seconds'] = round(self.clock() - started, 3)
                raise JudgeFailed('timeout', 'embedding') from exc
            except JudgeFailed:
                raise
            except Exception as exc:
                raise JudgeFailed('embedding_error', type(exc).__name__) from exc
            try:
                extra = self._vector_candidates(query_vector, {k for k, _ in pool}.union(excluded))
            except Exception as exc:
                raise JudgeFailed('vectors_unreadable', type(exc).__name__) from exc
            candidates, vector_keys = pool + extra, [k for k, _ in extra]
            self.last_choice.update(candidates=len(candidates), hybrid_candidates=len(pool),
                                    vector=vector_keys, vector_note=dict(self._vector_note))
            if not candidates:
                self.last_choice.update(status='empty', outcome='no_candidates', **timings)
                self._record('empty', started, candidates=0, picked=0, outcome='no_candidates', **timings)
                return []
            order = sorted(candidates, key=lambda it: hashlib.md5((query + it[0]).encode()).hexdigest())
            letters = {label: key for label, (key, _) in zip(labels_for(len(order)), order)}
            rows = self.memory._brain_read(lambda r: r.memories(letters.values()), default={})
            lines = [f'{letter}) {card_text(rows.get(key))}' for letter, key in letters.items()]
            prompt = prompts.text('memory.judge.wake') if wake else identity_text(prompts.text('memory.judge.prompt'), self.cfg)
            ctx_label = 'Autonomous activity context' if wake else identity_text('{user_name} just said', self.cfg)
            recent_block = '' if wake else format_recent_context(recent, cfg=self.cfg)
            user_parts = ([f'Natural association: {"enabled" if associate else "disabled"}'] if not wake else [])
            if recent_block:
                user_parts.append(f'Recent conversation (context only):\n{recent_block}')
            user_parts += [f'{ctx_label}: "{query[:QUERY_CHARS]}"', 'Saved memories:\n' + '\n'.join(lines)]
            future = self._submit(self._ask, [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': '\n\n'.join(user_parts)}])
            model_started = self.clock()
            try:
                text, usage = future.result(timeout=self.settings['timeout_seconds'])
            except (FutureTimeout, APITimeoutError) as exc:
                raise JudgeFailed('timeout', 'model') from exc
            except RequestNotSent as exc:
                raise JudgeFailed('request_error', _not_sent_detail(exc)) from exc
            except Exception as exc:
                raise JudgeFailed('request_error', type(exc).__name__) from exc
            finally:
                timings['model_seconds'] = round(self.clock() - model_started, 3)
            keys = parse_choice(text, letters, max_picks=max_picks)
            bodies = dict(candidates)
            picked = [(k, bodies[k]) for k in keys]
            outcome = 'chosen' if picked else 'normal_empty'
            self.last_choice.update(status='chosen' if picked else 'empty', outcome=outcome, usage=usage, **timings,
                                    candidates=len(candidates), picked=list(keys), vector=vector_keys)
        except JudgeFailed as failure:
            self._failed(failure.reason, started, len(candidates), failure.detail, **timings)
            raise
        with self._lock:
            self.failures = 0
        self._record('ok' if picked else 'empty', started, candidates=len(candidates), picked=len(picked), outcome=outcome, usage=usage, **timings)
        return picked

    def _failed(self, reason, started, candidates, detail='', **timings):
        self.last_choice.update(status='failed', reason=reason, detail=detail, candidates=candidates, picked=[], **timings)
        with self._lock:
            self.failures += 1
            if self.failures >= self.settings['breaker_failures']:
                self.open_until = self.clock() + self.settings['breaker_seconds']
        self._record('failed', started, reason=reason, detail=detail, candidates=candidates, picked=0, **timings)

    def _record(self, kind, started, **detail):
        self.last = {'time': self.memory.budget.clock(), 'kind': kind, 'seconds': round(self.clock() - started, 3), **detail}
        try:
            self.memory.store.append(self.memory.diagnostics, {'code': 'recall_judge', **self.last})
        except Exception:
            pass

    def status(self):
        try:
            day, waiting = self.memory.budget.category_totals(self.memory.cfg.id, None, COST_CATEGORY)
            spent = str((day + waiting).quantize(Decimal('0.0001')))
        except Exception:
            spent = None
        return {'enabled': self.enabled(), 'available': True, 'breaker_open': self.breaker_open(),
                'timeout_seconds': self.settings['timeout_seconds'], 'last': dict(self.last) if self.last else None, 'spent_today': spent}
