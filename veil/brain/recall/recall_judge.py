"""Relevance judge for automatic recall.

Chooses which candidates directly bear on the message, best first, or none (never writes/edits).
An explicit empty list means no memory this turn; only technical failures fall back to the pool.
"""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from decimal import Decimal
import hashlib
import json
import logging
import threading
import time

from openai import APITimeoutError

from veil import prompts
from veil.brain.recall.brain_retrieval import QueryEmbedder, RecallVector
from veil.brain.recall.recall_budget import excerpt
from veil.brain.recall.recall_rotation import CARD_CHARS
from veil.brain.storage.primitives import load_json_dict
from veil.core.agent_types import RequestNotSent, character_name, identity_text, user_name
from veil.core.model_client import CONNECTION_WARM_TIMEOUT_SECONDS
from veil.core.model_settings import request_config

COST_CATEGORY = 'recall_judge'
COST_ACCOUNTING = 'recall-judge'
MAX_OUTPUT_TOKENS = 200
QUERY_CHARS = 600
DEFAULTS = {'enabled': True, 'timeout_seconds': 2.5, 'vector_candidates': 8,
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
    for k, lo, hi in (('vector_candidates', 0, 16), ('breaker_failures', 1, 20), ('breaker_seconds', 5, 3600)):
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
    body = row.get('display') or row.get('body') or ''
    tags = ' '.join(t for t in tags if isinstance(t, str))[:30]
    title = ' '.join(title.split())[:60]
    available = CARD_CHARS - len(title) - len(tags) - 6
    preview = excerpt(body, row.get('matches', ()), lambda part: len(part) <= available)
    return ' | '.join(' '.join(p.split()) for p in (title, preview, tags) if p)


def labels_for(count):
    return [chr(65 + i) if i < 26 else f'{chr(65 + (i - 26) % 26)}{(i - 26) // 26 + 2}' for i in range(max(0, int(count)))]


def parse_choice(text, letters):
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise JudgeFailed('bad_json') from exc
    ids = data.get('ids') if isinstance(data, dict) else None
    if not isinstance(ids, list) or any(not isinstance(it, str) for it in ids):
        raise JudgeFailed('bad_format')
    picked = [letters[it] for it in dict.fromkeys(ids) if it in letters]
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
    def __init__(self, cfg, model, settings, *, store, budget, embedder, index=None, embedding_model='', vector_weight=0):
        self.cfg, self.model, self.settings = cfg, model, settings
        self.store, self.budget, self.embedder, self.index = store, budget, embedder, index
        self.embedding_model = embedding_model
        self.vector_weight = vector_weight
        self.switch_path, self.clock = f'{cfg.id}/recall-judge.json', time.monotonic
        self.failures, self.open_until, self.last = 0, 0.0, None
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='recall-judge')
        self._last_turn, self._keeper = 0.0, None
        self._keeper_stop, self._keeper_lock = threading.Event(), threading.Lock()

    def enabled(self):
        state = load_json_dict(self.store.root / self.switch_path)
        return state['enabled'] if state and type(state.get('enabled')) is bool else bool(self.settings['enabled'])

    def set_enabled(self, enabled):
        self.store.replace(self.switch_path, {'enabled': bool(enabled)})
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
            thread = self._keeper
        if thread is not None:
            thread.join(timeout=1.0)
        self._pool.shutdown(wait=False)

    def embed_query(self, text):
        client = self.embedder()
        if isinstance(client, QueryEmbedder):
            vec = client.embed(text[:QUERY_CHARS], timeout=self.settings['timeout_seconds'])
        else:
            vec = client.embed(text[:QUERY_CHARS])
        return RecallVector(tuple(vec)) if vec else vec

    def warm(self):
        if self.active():
            self._pool.submit(self._ping_connections)
        self._pool.submit(self._refresh_index)

    def _request(self, fn, arg, stage):
        activity = self.budget.background_activity(self.cfg.id)
        try:
            future = self._pool.submit(activity(fn), arg)
        except RuntimeError as exc:
            raise JudgeFailed('closed') from exc

        try:
            timeout = self.settings['timeout_seconds'] + (1.0 if stage == 'embedding' else 0)
            return future.result(timeout=timeout)
        except (FutureTimeout, APITimeoutError) as exc:
            raise JudgeFailed('timeout', stage) from exc
        except Exception as exc:
            if stage == 'embedding':
                raise JudgeFailed('embedding_error', type(exc).__name__) from exc
            detail = _not_sent_detail(exc) if isinstance(exc, RequestNotSent) else type(exc).__name__
            raise JudgeFailed('request_error', detail) from exc

    def _refresh_index(self):
        try:
            if (index := self.index) is not None:
                index.refresh()
                return bool((self.vector_weight or self.settings['vector_candidates']) and index.can_embed(self.embedding_model))
        except Exception as exc:
            logging.getLogger(__name__).warning('Recall index refresh failed (%s)', type(exc).__name__)
            return False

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
        # The keeper already refreshes the connection between turns.
        self._warm_model()
        while self.active():
            with self._keeper_lock:
                remaining = KEEPALIVE_WINDOW_SECONDS - (self.clock() - self._last_turn)
                if remaining <= 0:
                    self._keeper = None
                    return
            if self._keeper_stop.wait(min(KEEPALIVE_PING_SECONDS, remaining)):
                return
            if self.clock() - self._last_turn < KEEPALIVE_WINDOW_SECONDS and self.active():
                self._ping_connections()

    def _ping_connections(self):
        try:
            self.embedder().ping()
        except Exception:
            pass
        self._warm_model()

    def _warm_model(self):
        if not callable(factory := getattr(self.model, 'provider_client', None)):
            return
        try:
            provider = (request_config(self.cfg, 'background', MAX_OUTPUT_TOKENS, ceiling=True).provider
                        if getattr(self.cfg, 'models', None) is not None else self.cfg.provider)
            factory(provider).models.list(timeout=CONNECTION_WARM_TIMEOUT_SECONDS)
        except Exception:
            pass

    def vector_candidates(self, query_vector, taken, report):
        started = self.clock()
        note = {'skipped_dim': 0, 'skipped_model': False}
        report.update(vector_limit=self.settings['vector_candidates'], vector_note=note)
        try:
            if (index := self.index) is None:
                return []
            return index.vector_candidates(query_vector, model=self.embedding_model,
                                           limit=self.settings['vector_candidates'], excluded=taken, diagnostics=note)
        except Exception as exc:
            failure = JudgeFailed('vectors_unreadable', type(exc).__name__)
            self._record(started, report, failure)
            raise failure from exc

    def _ask(self, messages):
        cfg = request_config(self.cfg, 'background', MAX_OUTPUT_TOKENS, ceiling=True)
        output, pt, ct, cached = self.budget.request_model(
            cfg, self.model, messages, role='background', accounting=COST_ACCOUNTING, category=COST_CATEGORY,
            json_output=True, thinking='prefer_disabled', request_timeout=self.settings['timeout_seconds'])
        cached = getattr(cached, 'tokens', cached)
        return output, {k: (int(v or 0) if type(v) is int else 0)
                        for k, v in (('prompt_tokens', pt), ('completion_tokens', ct), ('cached_tokens', cached))}

    def _select(self, query, rows, timings, *, wake, associate, recent):
        order = sorted(rows, key=lambda key: hashlib.md5((query + key).encode()).hexdigest())
        letters = dict(zip(labels_for(len(order)), order))
        lines = [f'{letter}) {card_text(rows[key])}' for letter, key in letters.items()]
        prompt = prompts.text('memory.judge.wake') if wake else identity_text(prompts.text('memory.judge.prompt'), self.cfg)
        ctx_label = 'Autonomous activity context' if wake else identity_text('{user_name} just said', self.cfg)
        recent_block = '' if wake else format_recent_context(recent, cfg=self.cfg)
        user_parts = ([f'Natural association: {"enabled" if associate else "disabled"}'] if not wake else [])
        if recent_block:
            user_parts.append(f'Recent conversation (context only):\n{recent_block}')
        user_parts += [f'{ctx_label}: "{query[:QUERY_CHARS]}"', 'Saved memories:\n' + '\n'.join(lines)]
        messages = [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': '\n\n'.join(user_parts)}]
        model_started = self.clock()
        try:
            text, usage = self._request(self._ask, messages, 'model')
        finally:
            timings['model_seconds'] = round(self.clock() - model_started, 3)
        return parse_choice(text, letters), usage

    def prepare(self, query, *, wake=False):
        """None lets search embed normally. An empty vector prevents a second request."""
        report = dict(status='skipped', candidates=0, picked=[])
        if not self.enabled():
            report['reason'] = 'main_model'
        elif self.model is None or self.breaker_open():
            if self.breaker_open():
                report['reason'] = 'breaker_open'
            return None, report
        report.update(context_mode='wake' if wake else 'chat', model_seconds=0.0, vector=[])
        started = self.clock()
        try:
            if report.get('reason') != 'main_model':
                self._touch_connections()
            elif not self.vector_weight:
                return (), dict(report, embedding_wait_ms=0)
            vector = () if self._refresh_index() is False else self._request(self.embed_query, query, 'embedding')
        except Exception as exc:
            failure = exc if isinstance(exc, JudgeFailed) else JudgeFailed('embedding_error', type(exc).__name__)
            vector = ()
        else:
            failure = None
        elapsed = self.clock() - started
        report.update(embedding_wait_ms=round(elapsed * 1000, 1), embedding_seconds=round(elapsed, 3))
        if failure:
            self._record(started, report, failure)
        return vector or (), report

    def choose(self, query, rows, report, *, wake=False, recent=None, associate=False):
        started = self.clock()
        report.update(candidates=len(rows), model_seconds=0.0)
        if not rows:
            report.update(status='empty', outcome='no_candidates', picked=[])
        else:
            try:
                keys, usage = self._select(query, rows, report, wake=wake, associate=associate, recent=recent)
            except JudgeFailed as failure:
                self._record(started, report, failure)
                raise
            report.update(status='chosen' if keys else 'empty', outcome='chosen' if keys else 'normal_empty',
                          usage=usage, picked=keys)
        self._record(started, report)
        return report['picked']

    def _record(self, started, report, failure=None):
        with self._lock:
            if failure:
                report.update(status='failed', reason=failure.reason, detail=failure.detail, picked=[])
                self.failures += 1
                if self.failures >= self.settings['breaker_failures']:
                    self.open_until = self.clock() + self.settings['breaker_seconds']
            elif report['candidates']:
                self.failures = 0
        # The durable log contains counts and timings only, never candidate IDs or text.
        detail = {k: report[k] for k in ('reason', 'detail', 'outcome', 'usage', 'embedding_seconds', 'model_seconds') if k in report}
        self.last = {'time': self.budget.clock(), 'kind': 'ok' if report['picked'] else report['status'],
                     'seconds': round(self.clock() - started, 3), 'candidates': report.get('candidates', 0),
                     'picked': len(report['picked']), **detail}
        try:
            self.store.append(f'{self.cfg.id}/memory/_agent/diagnostics.jsonl', {'code': 'recall_judge', **self.last})
        except Exception:
            pass

    def status(self):
        try:
            day, waiting = self.budget.category_totals(self.cfg.id, None, COST_CATEGORY)
            spent = str((day + waiting).quantize(Decimal('0.0001')))
        except Exception:
            spent = None
        return {'enabled': self.enabled(), 'available': self.model is not None, 'breaker_open': self.breaker_open(),
                'timeout_seconds': self.settings['timeout_seconds'], 'last': dict(self.last) if self.last else None, 'spent_today': spent}
