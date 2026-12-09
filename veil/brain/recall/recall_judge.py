"""Ticket 382: a small relevance judge for automatic recall.

Ombre's automatic search is a keyword search with a vector side channel that almost never opens (docs/tickets/382). Lan's
everyday sentences rarely repeat the words a memory was written with, so memories that fit are missed while weakly related
ones fill the three slots. The judge looks at a short list (Ombre's visible hits plus the nearest memories by vector) and says
which of them bear directly on what she just said, best first, or none. It only chooses memories; it never writes, edits or
hides one, and it says nothing about how Peter should answer.

Ticket 419: the judge is no longer capped at two (three for autonomous wakes). It may name every
candidate that directly bears on the message; the whole-round memory budget in ``recall_budget``
decides how many of them actually fit in the request.

Failure rule (Lan, 2026-11-17): the judge answering "none" means no memory this turn, nothing is filled back from Ombre.
Only a technical failure (timeout, request error, broken JSON, no embedding, budget) falls back to today's recall (ticket 381).
Three failures in a row switch the judge off for a few minutes so a dead provider cannot slow every message.
"""
from veil.core.character_config import identity_text, user_name, character_name
import hashlib
import json
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import replace
from decimal import Decimal

from veil import prompts
from veil.core.model_settings import CONNECTION_WARM_TIMEOUT_SECONDS

COST_CATEGORY = 'recall_judge'
COST_ACCOUNTING = 'recall-judge'
MAX_OUTPUT_TOKENS = 200
QUERY_CHARS = 600
CARD_CHARS = 300

# H-8 on 2026-11-30: of 116 judge failures in the local diagnostics log, 90 were
# timeout/model at the 4.0 s request timeout, and successful calls already reached p99 4.3 s.
# 6.0 s is the value proposed by the P6-1/P6-4 audits for this exact experiment; it adds no
# retry or degradation path, only headroom for the same single judge call.
DEFAULTS = {'enabled': True, 'timeout_seconds': 6.0, 'ombre_candidates': 8, 'vector_candidates': 8,
            'breaker_failures': 3, 'breaker_seconds': 300}

# The same cold-socket cost the embedding client pays applies to the judge's own call (measured on
# this machine: 1.0 s cold against 0.45 s warm for api.deepseek.com). While a conversation is
# active, a free GET /models every KEEPALIVE_PING_SECONDS keeps both the embedding and the judge
# sockets open; the keeper stops after KEEPALIVE_WINDOW_SECONDS without a recall turn, so an idle
# Peter does not keep talking to the providers.
KEEPALIVE_PING_SECONDS = 40.0
KEEPALIVE_WINDOW_SECONDS = 600.0


def format_recent_context(recent, *, max_turns=2, user_clip=140, assistant_clip=100, cfg=None):
    rows, users = [], 0
    for item in reversed(list(recent or [])):
        if not isinstance(item, dict) or item.get('role') not in ('user', 'assistant'):
            continue
        cleaned = ' '.join(str(item.get('content') or '').split())
        if not cleaned:
            continue
        if item['role'] == 'user':
            rows.append((user_name(cfg), cleaned[:user_clip]))
            users += 1
            if users >= max_turns:
                break
        else:
            rows.append((character_name(cfg), cleaned[:assistant_clip]))
    rows.reverse()
    return '\n'.join(f'{speaker}: {line}' for speaker, line in rows)




def load_settings(raw):
    """[memory.recall_judge]; a bad value falls back to its default and never stops Peter from starting."""
    settings = dict(DEFAULTS)
    raw = raw if isinstance(raw, dict) else {}
    if type(raw.get('enabled')) is bool:
        settings['enabled'] = raw['enabled']
    value = raw.get('timeout_seconds')
    if type(value) in (int, float) and 0.5 <= value <= 10:
        settings['timeout_seconds'] = float(value)
    for key, low, high in (('ombre_candidates', 0, 24), ('vector_candidates', 0, 16), ('breaker_failures', 1, 20),
                           ('breaker_seconds', 5, 3600)):
        value = raw.get(key)
        if type(value) is int and low <= value <= high:
            settings[key] = value
    return settings


class JudgeFailed(Exception):
    """A technical failure: the caller keeps today's recall."""

    def __init__(self, reason, detail=''):
        super().__init__(f'{reason}: {detail}' if detail else reason)
        self.reason, self.detail = reason, detail


def split_card(raw):
    """(front matter, body) of one memory file, reading LF, CRLF and a UTF-8 BOM the same way.

    P6-S1 G-A04: 154/225 stored memories use CRLF, so a hard-coded '\n---\n' split made the judge
    read no body at all for most of the library. Only the marker search is newline-agnostic; the
    returned body keeps its original line endings."""
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', 'replace')
    if not isinstance(raw, str):
        return '', ''
    text = raw[1:] if raw.startswith('\ufeff') else raw
    first, newline, rest = text.partition('\n')
    if not newline or first.strip() != '---':
        return '', text
    lines = rest.splitlines(keepends=True)
    head = []
    for index, line in enumerate(lines):
        if line.strip() == '---':
            return ''.join(head), ''.join(lines[index + 1:])
        head.append(line)
    return '', text


def card_text(raw):
    """Title, keywords and both ends of one memory file: all the judge reads of it.

    Ticket 419: an ending-only question ("what was the last thing that happened?") used to be
    invisible to the judge because the card was only the opening. The card now also carries a short
    closing line, so the judge can recognise a memory whose relevant detail comes at its end without
    reading the whole body."""
    head, body = split_card(raw)
    if not head and not body:
        return ''
    title = re.search(r'^title:\s*(.*)$', head, re.M) or re.search(r'^name:\s*(.*)$', head, re.M)
    tags, inside = [], False
    for line in head.splitlines():
        if line.startswith('tags:'):
            inside = True
            continue
        if inside:
            if line.startswith('- '):
                tags.append(line[2:].strip().strip('\'"'))
            else:
                inside = False
    keywords = re.search(r'(?:关键词|检索词)[：:](.*)', body)
    plain = ' '.join(body.split())
    opening = plain[:150]
    closing = ''
    if plain:
        tail = plain[-130:]
        if len(tail) > 24 and tail not in opening:
            closing = '…ending: ' + tail
    parts = [(title.group(1).strip().strip('\'"')[:60] if title else ''),
             (keywords.group(1).strip()[:60] if keywords else ''),
             ('…opening: ' + opening[:90]) if opening else '',
             closing[:130],
             ' '.join(tags)[:30]]
    return ' | '.join(part for part in parts if part)[:CARD_CHARS]


def labels_for(count):
    """A..Z, then A2..Z2 etc. — always parseable, so 32 candidates never become punctuation."""
    result = []
    for index in range(max(0, int(count))):
        if index < 26:
            result.append(chr(65 + index))
        else:
            result.append(f'{chr(65 + (index - 26) % 26)}{(index - 26) // 26 + 2}')
    return result


def parse_choice(text, letters, max_picks=None):
    """The picked ids, or JudgeFailed when the answer is not what was asked for. [] is a valid answer.

    Ticket 419: no default cap. The judge may name every memory it was offered; the request budget
    decides how many of them are actually injected."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise JudgeFailed('bad_json') from exc
    ids = data.get('ids') if isinstance(data, dict) else None
    if not isinstance(ids, list) or any(not isinstance(item, str) for item in ids):
        raise JudgeFailed('bad_format')
    picked = [letters[item] for item in dict.fromkeys(ids) if item in letters]
    if max_picks is not None:
        picked = picked[:max_picks]
    if ids and not picked:
        raise JudgeFailed('bad_format', 'none of the letters was offered')
    return picked


class RecallJudge:
    def __init__(self, memory, cfg, model, settings):
        self.memory, self.cfg, self.model, self.settings = memory, cfg, model, settings
        self.switch_path = f'{memory.cfg.id}/recall-judge.json'
        self.clock = time.monotonic
        self.failures = 0
        self.open_until = 0.0
        self.last = None
        # Ticket 391: IDs the judge was shown and picked, for the read-only recall panel (never text).
        self.last_choice = {'status': 'skipped', 'candidates': 0, 'picked': [], 'vector': []}
        self._embedder = None
        self._files = {}
        self._brain_rows = None
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='recall-judge')
        self._last_turn = 0.0
        self._keeper = None
        self._keeper_stop = threading.Event()
        self._keeper_lock = threading.Lock()
        self._warm_lock = threading.Lock()
        self._warming = None
        self._closed = False

    # --- the switch (Lan's): a file read every turn, so turning it off acts at once, nothing else changes ---
    def enabled(self):
        try:
            state = json.loads((self.memory.store.root / self.switch_path).read_text(encoding='utf-8'))
            if isinstance(state, dict) and type(state.get('enabled')) is bool:
                return state['enabled']
        except (OSError, ValueError):
            pass
        return bool(self.settings['enabled'])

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
            self._closed = True
            self._keeper_stop.set()
            keeper, warming = self._keeper, self._warming
        for thread in (keeper, warming):
            if thread is not None and thread.is_alive():
                thread.join(timeout=1.0)
        self._pool.shutdown(wait=False)

    # --- one turn ---------------------------------------------------------------------------------------
    def make_embedder(self):
        from dotenv import dotenv_values
        from pathlib import Path
        from veil.brain.recall.recall_relevance import QueryEmbedder
        from veil.core.runtime_env import env_file
        # P2-B: same instance-scoped key as Memory.embedder(); never the repository .env in a test instance.
        key = dotenv_values(env_file(self.memory.cfg), interpolate=False,
                            encoding='utf-8-sig').get('EMBED_API_KEY')
        if not key or not key.strip():
            raise JudgeFailed('no_embedding_key')
        memory_cfg = self.memory.cfg.memory
        return QueryEmbedder(memory_cfg['base_url'], memory_cfg['model'], key.strip(),
                             timeout=self.settings['timeout_seconds'])

    def _embed(self, text):
        """One embedding request, booked like every other vector request (estimate first, settled with the reported usage), so
        a paid embedding model could not slip past the daily ceiling. A refusal by the budget is a failure of the judge only."""
        if self._embedder is None:
            self._embedder = self.make_embedder()   # kept: its connection is reused on the next turn
        memory_cfg = self.memory.cfg.memory
        rate = Decimal(str(memory_cfg['input_cny_per_million']))
        text = text[:QUERY_CHARS]
        tokens = max(512, len(text.encode('utf-8')))
        budget = self.memory.budget
        reservation = budget.estimate(self.memory.cfg.id, memory_cfg['model'], tokens, rate)
        settled, usage, accounting = Decimal(tokens) * rate / Decimal(1_000_000), None, 'embedding-estimate'
        try:
            vector = self._embedder.embed(text)
            reported = getattr(self._embedder, 'usage_tokens', None)
            if type(reported) is int and reported > 0:
                amount = Decimal(reported) * rate / Decimal(1_000_000)
                if amount <= reservation[1]:
                    settled, usage, accounting = amount, reported, 'embedding-usage'
            return vector
        finally:
            budget.settle_estimate(reservation, accounting=accounting, settled_amount=settled, usage_tokens=usage)

    def warm(self):
        """Build the embedder and open both recall connections in the background right after start,
        so the first message of a session does not pay a handshake."""
        def build():
            try:
                self._embed('hello')
            except Exception:
                pass
        self._pool.submit(build)
        self._warm_model_async()

    def prefetch(self, query):
        """Start embedding her sentence now, so it overlaps with Ombre's own search instead of adding to it."""
        self._touch_connections()
        try:
            future = self._pool.submit(self._embed, query)
        except RuntimeError:
            # The judge was closed between the touch and the submit: hand the caller its normal
            # technical-failure path instead of raising out of the chat turn.
            future = Future()
            future.set_exception(JudgeFailed('closed'))
            return future
        # On the first turn after an idle pause both sockets are cold; this warm-up runs beside the
        # embedding so the judge call starts on a kept-alive connection instead of paying its own
        # handshake after the embedding wait. It gets its own daemon thread: the free listing can
        # block far longer than one embedding and must never hold a recall worker.
        self._warm_model_async()
        # A memory write between turns makes the book index reload from brain.db; that read needs no
        # query vector, so it runs now, while the embedding is in flight, instead of after the wait
        # (it measured 0.31 s of the old synchronous turn).
        try:
            index = self._index()
            if index is not None:
                index.refresh()
        except Exception:
            pass  # the search below records the real failure; a cold index is not fatal
        return future

    # --- keeping the two recall sockets warm between turns ----------------------------------------
    def _touch_connections(self):
        """A recall turn just started: keep both HTTPS pools alive while the conversation is active.

        The keeper only sends the free GET /models listing, never an embedding or chat request, so it
        books nothing and costs nothing. Both providers keep an idle socket open long past one chat
        turn (>=120 s measured here) while httpx drops it after five seconds; this is what turns the
        next turn's two handshakes into reused sockets."""
        with self._keeper_lock:
            if self._closed:
                return
            self._last_turn = self.clock()
            if self._keeper is not None and self._keeper.is_alive():
                return
            self._keeper_stop.clear()
            self._keeper = threading.Thread(target=self._keep_connections, name='recall-keepalive',
                                            daemon=True)
            self._keeper.start()

    def _keep_connections(self):
        try:
            while not self._keeper_stop.is_set():
                if not self.active():
                    return  # switched off or paused: stop sending provider traffic at once
                remaining = KEEPALIVE_WINDOW_SECONDS - (self.clock() - self._last_turn)
                if remaining <= 0:
                    with self._keeper_lock:
                        if self.clock() - self._last_turn <= KEEPALIVE_WINDOW_SECONDS:
                            continue  # a new turn arrived while this keeper was about to expire
                        self._keeper = None
                        return
                if self._keeper_stop.wait(min(KEEPALIVE_PING_SECONDS, remaining)):
                    return
                if (self.clock() - self._last_turn <= KEEPALIVE_WINDOW_SECONDS
                        and self.active()):
                    self._ping_connections()
        finally:
            with self._keeper_lock:
                if self._keeper is threading.current_thread():
                    self._keeper = None

    def _ping_connections(self):
        ping = getattr(self._embedder, 'ping', None)
        if callable(ping):
            try:
                ping()
            except Exception:
                pass
        self._warm_model()

    def _warm_model_async(self):
        """Open the judge connection off the recall pool: a blocked listing must not delay a query."""
        with self._warm_lock:
            if self._closed or (self._warming is not None and self._warming.is_alive()):
                return
            self._warming = threading.Thread(target=self._warm_model, name='recall-warm', daemon=True)
            self._warming.start()

    def _warm_model(self):
        factory = getattr(self.model, 'provider_client', None)
        if not callable(factory):
            return
        try:
            factory(dict(self.cfg.provider)).models.list(timeout=CONNECTION_WARM_TIMEOUT_SECONDS)
        except Exception:
            pass

    def _index(self):
        """The book index this judge reads, or None when the memory layer keeps no Brain database."""
        from veil.brain.recall import brain_retrieval
        authority = getattr(self.memory, 'brain_authority', None)
        if authority is None:
            return None
        settings = brain_retrieval.load_settings(
            (getattr(getattr(self.memory, 'cfg', None), 'memory', {}) or {}).get('retrieval'))
        return brain_retrieval.get_index(authority.db_path, settings)

    def _vector_candidates(self, query_vector, taken):
        self._vector_note = {'skipped_dim': 0, 'skipped_model': False}
        index = self._index()
        if index is None:
            return []
        current_model = str((getattr(self.memory, 'cfg', None) and
                             getattr(self.memory.cfg, 'memory', {}) or {}).get('model') or '').strip()
        return index.vector_candidates(
            query_vector, model=current_model, limit=self.settings['vector_candidates'],
            excluded=taken, diagnostics=self._vector_note,
        )

    def _ask(self, messages):
        """Runs in a worker: reserve, one call, settle. A late answer after the caller gave up is still settled."""
        request_cfg = replace(self.cfg, provider=dict(self.cfg.provider), max_output_tokens=MAX_OUTPUT_TOKENS)
        budget = self.memory.budget
        try:
            reservation, amount = budget.reserve(
                request_cfg, messages=messages, accounting=COST_ACCOUNTING, category=COST_CATEGORY)
        except TypeError:
            reservation, amount = budget.reserve(
                request_cfg, accounting=COST_ACCOUNTING, category=COST_CATEGORY)
        # The chat turn that asked for this already holds the model-settings locks, so a request from this worker thread
        # must not wait for them again (it would always time out). Like Chat._model_call: the lock-free request function with a
        # provider snapshot; a model without one (a test's fake) is called as it is.
        call = getattr(self.model, '__dict__', {}).get('raw') or self.model
        extra = {'_provider': dict(self.cfg.provider)} if call is not self.model else {}
        budget.mark_dispatched(reservation)   # from here a restart keeps the reserved cost: the provider may have been asked
        try:
            output, prompt_tokens, completion_tokens, cached_tokens = call(
                messages, json_output=True, max_tokens=MAX_OUTPUT_TOKENS, thinking='disabled',
                request_timeout=self.settings['timeout_seconds'], **extra)
        except Exception as exc:
            from veil.core.agent_types import RequestNotSent
            if isinstance(exc, RequestNotSent) and callable(getattr(budget, 'release_not_sent', None)):
                budget.release_not_sent(reservation)
            else:
                budget.settle_estimate((reservation, amount), accounting=f'{COST_ACCOUNTING}-failed')
            raise
        try:
            budget.settle(reservation, request_cfg, prompt_tokens, completion_tokens, cached_tokens,
                          accounting=COST_ACCOUNTING, category=COST_CATEGORY)
        except Exception:
            budget.settle_estimate((reservation, amount), accounting=f'{COST_ACCOUNTING}-usage-invalid')
        self._last_usage = {
            'prompt_tokens': int(prompt_tokens or 0) if type(prompt_tokens) is int else 0,
            'completion_tokens': int(completion_tokens or 0) if type(completion_tokens) is int else 0,
            'cached_tokens': int(cached_tokens or 0) if type(cached_tokens) is int else 0,
        }
        return output

    def choose(self, query, pool, prefetched, *, wake=False, max_picks=None, candidate_limit=None,
               recent=None, excluded=(), embedding_wait_expired=False):
        """(key, body) pairs the judge picked, best first; [] when it says none. Raises JudgeFailed on a technical failure."""
        started = self.clock()
        # P6-S1 G-A12: the embedding request and the judge model request are separate calls with
        # separate failure modes; one shared deadline let a slow embedding consume the model's whole
        # budget and every failure came back as timeout:model. Each call keeps the configured timeout
        # (the timeout parameter itself is unchanged and still waiting for the S4 experiment).
        embed_deadline = started + self.settings['timeout_seconds'] + 0.5
        timings = {'embedding_seconds': 0.0, 'model_seconds': 0.0}
        candidates, picked = [], []
        self._last_usage = {}
        self.last_choice = {'status': 'running', 'candidates': 0, 'picked': [], 'vector': [],
                            'context_mode': 'wake' if wake else 'chat',
                            'hybrid_limit': (self.settings['ombre_candidates']
                                             if candidate_limit is None else candidate_limit),
                            'vector_limit': self.settings['vector_candidates'],
                            **timings}
        try:
            pool = list(pool)[:self.settings['ombre_candidates'] if candidate_limit is None else candidate_limit]
            try:
                # Brain retrieval already waited the full interval on this same future.
                wait = 0 if embedding_wait_expired else max(0.05, embed_deadline - self.clock())
                query_vector = prefetched.result(timeout=wait)
                timings['embedding_seconds'] = round(self.clock() - started, 3)
            except FutureTimeout as exc:
                timings['embedding_seconds'] = round(self.clock() - started, 3)
                raise JudgeFailed('timeout', 'embedding') from exc
            except JudgeFailed:
                raise
            except Exception as exc:
                raise JudgeFailed('embedding_error', type(exc).__name__) from exc
            try:
                extra = self._vector_candidates(query_vector, {key for key, _ in pool}.union(excluded))
            except JudgeFailed:
                raise
            except Exception as exc:
                raise JudgeFailed('vectors_unreadable', type(exc).__name__) from exc
            candidates = pool + extra
            vector_keys = [key for key, _ in extra]
            self.last_choice.update({'candidates': len(candidates),
                                     'hybrid_candidates': len(pool),
                                     'vector': vector_keys,
                                     'vector_note': dict(getattr(self, '_vector_note', {}) or {})})
            if not candidates:
                self.last_choice.update({'status': 'empty', 'outcome': 'no_candidates', **timings})
                self._record('empty', started, candidates=0, picked=0, outcome='no_candidates', **timings)
                return []
            order = sorted(candidates, key=lambda item: hashlib.md5((query + item[0]).encode()).hexdigest())
            letters = {label: key for label, (key, _) in zip(labels_for(len(order)), order)}
            lines = []
            for letter, key in letters.items():
                raw = self._raw(key) if callable(getattr(self, '_raw', None)) else None
                lines.append(f'{letter}) {card_text(raw or self.memory.raw_content_for(key))}')
            prompt = prompts.text('memory.judge.wake') if wake else identity_text(prompts.text('memory.judge.prompt'), self.cfg)
            context_label = 'Autonomous activity context' if wake else identity_text('{user_name} just said', self.cfg)
            recent_block = '' if wake else format_recent_context(recent, cfg=self.cfg)
            user_parts = []
            if recent_block:
                user_parts.append('Recent conversation (context only; judge relevance to the latest message):\n'
                                  + recent_block)
            user_parts.append('%s: "%s"' % (context_label, query[:QUERY_CHARS]))
            user_parts.append('Saved memories:\n' + '\n'.join(lines))
            messages = [{'role': 'system', 'content': prompt},
                        {'role': 'user', 'content': '\n\n'.join(user_parts)}]
            future = self._pool.submit(self._ask, messages)
            model_started = self.clock()
            model_deadline = model_started + self.settings['timeout_seconds'] + 0.5
            try:
                text = future.result(timeout=max(0.05, model_deadline - self.clock()))
                timings['model_seconds'] = round(self.clock() - model_started, 3)
            except FutureTimeout as exc:
                timings['model_seconds'] = round(self.clock() - model_started, 3)
                raise JudgeFailed('timeout', 'model') from exc
            except JudgeFailed:
                raise
            except Exception as exc:
                raise JudgeFailed('request_error', type(exc).__name__) from exc
            keys = parse_choice(text, letters, max_picks=max_picks)
            bodies = dict(candidates)
            picked = [(key, bodies[key]) for key in keys]
            usage = dict(getattr(self, '_last_usage', {}) or {})
            outcome = 'chosen' if picked else 'normal_empty'
            self.last_choice.update({'status': 'chosen' if picked else 'empty', 'outcome': outcome,
                                     'usage': usage, **timings,
                                     'candidates': len(candidates), 'picked': list(keys), 'vector': vector_keys})
        except JudgeFailed as failure:
            self._failed(failure.reason, started, len(candidates), failure.detail, **timings)
            raise
        with self._lock:
            self.failures = 0
        self._record('ok' if picked else 'empty', started, candidates=len(candidates),
                     picked=len(picked), outcome='chosen' if picked else 'normal_empty',
                     usage=dict(getattr(self, '_last_usage', {}) or {}), **timings)
        return picked

    # --- bookkeeping --------------------------------------------------------------------------------------
    def _failed(self, reason, started, candidates, detail='', **timings):
        # P6-S1 G-A12: keep the failure stage and the two timings visible, so P4/P5 can tell
        # "normal empty recall", "embedding failed", "judge model failed" and "degraded to pool" apart.
        self.last_choice.update({'status': 'failed', 'reason': reason, 'detail': detail,
                                 'candidates': candidates, 'picked': [], **timings})
        with self._lock:
            self.failures += 1
            if self.failures >= self.settings['breaker_failures']:
                self.open_until = self.clock() + self.settings['breaker_seconds']
        self._record('failed', started, reason=reason, detail=detail, candidates=candidates,
                     picked=0, **timings)

    def _record(self, kind, started, **detail):
        seconds = round(self.clock() - started, 3)
        self.last = {'time': self.memory.budget.clock(), 'kind': kind, 'seconds': seconds, **detail}
        try:
            self.memory.store.append(self.memory.diagnostics, {'time': self.last['time'], 'code': 'recall_judge',
                                                                'kind': kind, 'seconds': seconds, **detail})
        except Exception:
            pass

    def status(self):
        try:
            day, waiting = self.memory.budget.category_totals(self.memory.cfg.id, None, COST_CATEGORY)
            spent = str((day + waiting).quantize(Decimal('0.0001')))
        except Exception:
            spent = None
        return {'enabled': self.enabled(), 'available': True, 'breaker_open': self.breaker_open(),
                'timeout_seconds': self.settings['timeout_seconds'], 'last': dict(self.last) if self.last else None,
                'spent_today': spent}
