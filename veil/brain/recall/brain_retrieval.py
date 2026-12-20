"""Ticket 430 / P1: retrieval from VEIL Brain's own store.

Brain is the only retrieval backend (P3-2); the recall judge, dedup, cooldown, budget and the
authoritative read/write path are unchanged.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import time
from decimal import Decimal
from operator import mul
from pathlib import Path

from veil.brain.storage.brain_read import BrainRead, model_recall_rows
from veil.core.agent_types import RequestNotSent

RESULT_IDS_MARKER = '=== brain:result-ids ==='
# Extra search hits asked for beyond the three slots, so archived or hidden ones can be dropped without emptying a slot.
SEARCH_SPARE_HITS = 5

DEFAULTS = {
    'backend': 'brain',
    'weight_vector': 0.65,
    'weight_keyword': 0.35,
    # P6-S5: auditable Chinese stopword filtering for BM25 only (off by default until verified).
    'stopwords_enabled': False,
    # P6-S5: explicit hybrid retrieval candidate count K (also bounds judge's hybrid pool).
    'candidate_k': 8,
}
WORD = re.compile(r'[\u4e00-\u9fffA-Za-z0-9_]')
DATE = re.compile(r'(\d{4})-(\d{2})-(\d{2})')

# P6-S5 auditable Chinese stopword list (BM25 lexical channel only; never alters raw query or
# embedding input). Deliberately excludes dates/time anchors (今天/昨天/明天/现在/刚才/以前/上次),
# negations (不/没/没有/别/不是), promises/agreements (约定/说好/答应), people/nicknames/pronouns
# carrying relational subject, and meaningful Chinese/English colloquialisms.
CHINESE_STOPWORDS = frozenset("""
的 了 是 在 这 那 这个 那个 这些 那些 一个 一种 什么 怎么 怎样 为什么
吗 呢 啊 吧 呀 哦 嗯 哈 嘛 啦 就 都 也 还 又 很 太 更 最 有 会 能 可以 要 想 觉得 知道
已经 一直 还是 但是 因为 所以 如果 然后 而且 只是 就是 真的 有点 一些 事情 时候 感觉 自己 一样
""".split())

# Protected terms that must never be added to CHINESE_STOPWORDS (checked by unit tests).
PROTECTED_TERMS = frozenset("""
今天 昨天 明天 现在 刚才 以前 上次 那天 那晚 去年 前年
不 没 没有 别 不要 不能 不是
约定 说好 答应 保证 记得 纪念日
我 你 她 他 我们 你们 他们 peter lan
""".split())


def created_date(value):
    """YYYY-MM-DD of a stored created timestamp, or '' when it cannot be read as a valid date."""
    match = DATE.search(str(value or ''))
    if not match:
        return ''
    text = '%s-%s-%s' % match.groups()
    try:
        from datetime import date
        date.fromisoformat(text)
    except ValueError:
        return ''
    return text


def load_settings(raw):
    raw = raw if isinstance(raw, dict) else {}
    settings = dict(DEFAULTS)
    for key in ('weight_vector', 'weight_keyword'):
        value = raw.get(key)
        if type(value) in (int, float) and 0 <= float(value) <= 1:
            settings[key] = float(value)
    total = settings['weight_vector'] + settings['weight_keyword']
    if total <= 0:
        settings['weight_vector'], settings['weight_keyword'] = 0.65, 0.35
    else:
        settings['weight_vector'] /= total
        settings['weight_keyword'] /= total
    if type(raw.get('stopwords_enabled')) is bool:
        settings['stopwords_enabled'] = raw['stopwords_enabled']
    candidate_k = raw.get('candidate_k')
    if type(candidate_k) is int and 1 <= candidate_k <= 32:
        settings['candidate_k'] = candidate_k
    return settings


def tokenize(text, *, stopwords_enabled=False):
    """jieba words, lower-cased; punctuation and whitespace tokens are dropped.

    When ``stopwords_enabled`` is True, removes only auditable function words in
    ``CHINESE_STOPWORDS`` for BM25 scoring. Raw query and embedding input are untouched.
    """
    import jieba
    jieba.setLogLevel(60)
    stopwords = CHINESE_STOPWORDS if stopwords_enabled else None
    tokens = []
    for piece in jieba.lcut(text or ''):
        piece = piece.strip().lower()
        if not piece or not WORD.search(piece):
            continue
        if stopwords is not None and piece in stopwords:
            continue
        tokens.append(piece)
    return tokens


class RecallVector(tuple):
    """One prefetched embedding; its hybrid and judge passes may share scores for one row snapshot."""
    scored = None


class BrainIndex:
    """Read-only index over brain.db. Rebuilt when the file changes; never writes to it."""

    def __init__(self, db_path, *, weight_vector=0.65, weight_keyword=0.35, stopwords_enabled=False):
        self.db_path = Path(db_path)
        self.weight_vector = weight_vector
        self.weight_keyword = weight_keyword
        self.stopwords_enabled = bool(stopwords_enabled)
        self.lock = threading.RLock()
        self.signature = None
        self.rows = []
        self.bm25 = None
        self.embedding_model = ''

    def _signature(self):
        try:
            stat = self.db_path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _load(self):
        from rank_bm25 import BM25Okapi

        rows = []
        with BrainRead(self.db_path) as reader:
            reader.connection.execute('BEGIN')
            embedding_model = reader.embedding_model()
            source = model_recall_rows(
                reader.connection, 'm.id,m.created,m.importance,m.title,m.body,m.body_sha256', legacy_reader=True)

            def corpus():
                for key, created, importance, title, body, revision in source:
                    rows.append((key, created, importance, title or '', self._body_revision(body, revision)))
                    yield tokenize((title or '') + '\n' + (body or ''),
                                   stopwords_enabled=self.stopwords_enabled)

            try:
                bm25 = BM25Okapi(corpus())
            except ZeroDivisionError:
                bm25 = None  # rank_bm25 has no average length/IDF for an empty lexicon.
        self.rows, self.bm25, self.embedding_model = rows, bm25, embedding_model

    def refresh(self, force=False):
        signature = self._signature()
        if signature is None:
            raise FileNotFoundError('brain.db is missing')
        with self.lock:
            if force or signature != self.signature:
                self._load()
                self.signature = signature
        return self

    @staticmethod
    def _body_revision(body, stored):
        return stored or hashlib.sha256((body or '').encode('utf-8')).hexdigest()

    def _winner_content(self, ranked_rows):
        expected = {row[0]: row[3:] for row in ranked_rows}
        with BrainRead(self.db_path) as reader:
            rows = model_recall_rows(
                reader.connection, 'm.id,m.title,m.body,m.body_sha256',
                ' AND m.id IN (SELECT value FROM json_each(?))', (json.dumps(list(expected)),), legacy_reader=True)
            return {key: (title or '', body or '') for key, title, body, revision in rows
                    if expected[key] == (title or '', self._body_revision(body, revision))}

    def _vector_scores(self, query_vector, rows, embedding_model, diag):
        if not query_vector or not rows:
            return {}
        shared = isinstance(query_vector, RecallVector)
        previous = query_vector.scored if shared else None
        if previous and previous[0] is rows and previous[1] == embedding_model:
            diag['skipped_dim'] = previous[3]
            return previous[2]
        scores = {}
        try:
            query_norm = math.sqrt(sum(map(mul, query_vector, query_vector)))
        except (TypeError, ValueError):
            return scores
        with BrainRead(self.db_path) as reader:
            reader.connection.execute('BEGIN')
            if reader.embedding_model() != embedding_model:
                return scores
            for key, vector in reader.vector_rows(row[0] for row in rows):
                if len(vector) != len(query_vector):
                    diag['skipped_dim'] += 1
                    continue
                scores[key] = max(0.0, cosine(query_vector, vector, query_norm=query_norm))
        if shared:
            query_vector.scored = rows, embedding_model, scores, diag['skipped_dim']
        return scores

    def _keyword_scores(self, bm25, rows, query):
        if bm25 is None:
            return {}
        tokens = tokenize(query, stopwords_enabled=self.stopwords_enabled)
        if not tokens:
            return {}
        raw = bm25.get_scores(tokens)
        scores = {rows[index][0]: float(score) for index, score in enumerate(raw)}
        if not any(score > 0 for score in scores.values()):
            qset = set(tokens)
            for row, frequencies in zip(rows, bm25.doc_freqs):
                if overlap := len(qset.intersection(frequencies)):
                    scores[row[0]] = float(overlap)
        return scores

    def search(self, query, limit=8, embedder=None, *, query_vector=None,
               model='', date_from='', date_to='', diagnostics=None, weights=None, _retry=True):
        """Rank visible memories: vector cosine plus BM25, normalized and fused.

        P6-S1: (a) the caller may pass one shared query vector, so one turn pays for one embedding;
        (b) only vectors written by the configured embedding model, with the same dimension as the
        query vector, enter the vector channel — a mismatched model/size degrades to the keyword
        channel with a diagnostic instead of mixing incompatible vectors; (c) date_from/date_to
        filter by created day, inclusive, and report how many rows were filtered.
        """
        start_date = created_date(date_from) if date_from else ''
        end_date = created_date(date_to) if date_to else ''
        if date_from and not start_date:
            raise ValueError('invalid date_from')
        if date_to and not end_date:
            raise ValueError('invalid date_to')
        if start_date and end_date and start_date > end_date:
            raise ValueError('date_from is later than date_to')
        if query_vector is None and embedder is not None:
            with self.lock:
                self.refresh()
                prior_model = self.embedding_model
                can_embed = self.rows and (not model or not prior_model or str(model).strip() == prior_model)
        else:
            can_embed = False
        if can_embed:
            # The dual channel does not need a second paid query if one already ran this turn.
            query_vector = (getattr(embedder, 'embed', None) or embedder)(query)
        with self.lock:
            self.refresh()
            all_rows, bm25, embedding_model = self.rows, self.bm25, self.embedding_model
            mismatch = bool(model and embedding_model and str(model).strip() != embedding_model)
        diag = diagnostics if isinstance(diagnostics, dict) else {}
        diag.update({'model_mismatch': mismatch, 'skipped_dim': 0, 'skipped_created': 0,
                     'date_filtered': 0, 'embedding_model': embedding_model,
                     'keyword_only': False})
        if not all_rows:
            diag.update({'count': 0, 'keyword_only': bool(query_vector is None and embedder is None),
                         'stopwords_enabled': self.stopwords_enabled, 'candidate_k': int(limit)})
            return []
        # BM25 scores are indexed by the full visible list; compute them before any date filter
        # narrows the rows, then filter the row list without breaking that alignment.
        keyword_scores = self._keyword_scores(bm25, all_rows, query)
        rows = all_rows
        if start_date or end_date:
            kept = []
            for row in rows:
                when = created_date(row[1])
                if not when:
                    diag['skipped_created'] += 1
                    continue
                if (start_date and when < start_date) or (end_date and when > end_date):
                    diag['date_filtered'] += 1
                    continue
                kept.append(row)
            rows = kept
        original_vector = query_vector
        if mismatch:
            query_vector = None
        try:
            vector_scores = self._vector_scores(query_vector, rows, embedding_model, diag)
        except (sqlite3.Error, ValueError):
            vector_scores = {}
        vector_top = max(vector_scores.values(), default=0.0) or 1.0
        keyword_top = max(keyword_scores.values(), default=0.0) or 1.0
        # A keyword-only call has no query vector. If the operator set weight_keyword=0 for the
        # normal vector search, still give the only available channel a real weight; otherwise
        # every BM25 hit would score 0 and the documented local fallback would return nothing.
        vector_weight, keyword_weight = weights or (self.weight_vector, self.weight_keyword)
        if query_vector is None:
            vector_weight, keyword_weight = 0.0, keyword_weight or 1.0
        scored = []
        for row in rows:
            memory_id = row[0]
            score = (vector_weight * vector_scores.get(memory_id, 0.0) / vector_top
                     + keyword_weight * keyword_scores.get(memory_id, 0.0) / keyword_top)
            if score <= 0:
                continue
            try:
                importance = int(row[2] or 5)
            except (TypeError, ValueError):
                importance = 5
            score += min(0.05, max(0.0, (importance - 5) * 0.01))
            scored.append((score, memory_id, row))
        scored.sort(key=lambda item: (-item[0], item[1]))
        winners = scored[:limit]
        content = self._winner_content([row for _, _, row in winners]) if winners else {}
        if len(content) != len(winners) and _retry:
            self.refresh(force=True)
            return self.search(query, limit, query_vector=original_vector, model=model, date_from=date_from,
                               date_to=date_to, diagnostics=diag, weights=weights, _retry=False)
        result = [{'id': key, 'title': content[key][0], 'body': content[key][1],
                   'created': created or '', 'importance': importance, 'score': round(score, 6)}
                  for score, key, (_, created, importance, *_) in winners if key in content]
        diag.update({'count': len(result), 'keyword_only': bool(query_vector is None),
                     'stopwords_enabled': self.stopwords_enabled, 'candidate_k': int(limit)})
        return result

    def vector_candidates(self, query_vector, *, model='', limit=8, excluded=(), diagnostics=None, _retry=True):
        """Top visible memories by vector similarity, reusing the cached BrainIndex."""
        diag = diagnostics if isinstance(diagnostics, dict) else {}
        diag.update({'skipped_dim': 0, 'skipped_model': False})
        if not query_vector:
            return []
        with self.lock:
            self.refresh()
            rows, embedding_model = self.rows, self.embedding_model
            if not rows:
                return []
            if model and embedding_model and str(model).strip() != embedding_model:
                diag.update({'skipped_model': True, 'stored_model': embedding_model,
                             'current_model': str(model).strip()})
                return []
        scores = self._vector_scores(query_vector, rows, embedding_model, diag)
        taken = set(excluded)
        ranked = sorted(((score, key) for key, score in scores.items() if key not in taken), reverse=True)
        keys = [key for _, key in ranked[:min(limit, 30)]] if limit > 0 else []
        selected = set(keys)
        content = self._winner_content([row for row in rows if row[0] in selected]) if keys else {}
        if len(content) != len(keys) and _retry:
            self.refresh(force=True)
            return self.vector_candidates(query_vector, model=model, limit=limit, excluded=taken,
                                          diagnostics=diag, _retry=False)
        return [(key, f'[bucket_id:{key}]\n{content[key][1].strip()}') for key in keys if key in content]


_INDICES = {}
_INDEX_LOCK = threading.Lock()


def get_index(db_path, settings):
    stopwords = bool(settings.get('stopwords_enabled', False))
    key = (Path(db_path).resolve(), stopwords)
    with _INDEX_LOCK:
        index = _INDICES.get(key)
        if index is None:
            index = BrainIndex(db_path, stopwords_enabled=stopwords)
            _INDICES[key] = index
            # Bounded cache: a long-lived process that edits settings must not retain an unbounded
            # number of full book indexes.
            while len(_INDICES) > 32:
                _INDICES.pop(next(iter(_INDICES)))
    return index


def format_hit(item):
    return '[bucket_id:%s] %s\n%s' % (item['id'], item['title'], item['body'])


def render(results):
    """Render ranked Brain search results as [bucket_id:...] blocks with an explicit ID footer."""
    if not results:
        return ''
    lines = [format_hit(item) for item in results]
    ids = json.dumps({'bucket_ids': [item['id'] for item in results]}, ensure_ascii=False)
    return '\n\n'.join(lines) + f'\n\n{RESULT_IDS_MARKER}\n```json\n{ids}\n```'


def search_rows(db_path, query, limit=8, embedder=None, settings=None, *, query_vector=None,
                model='', date_from='', date_to=''):
    settings = settings or DEFAULTS
    index = get_index(db_path, settings)
    started = time.monotonic()
    diagnostics = {}
    results = index.search(query, limit=limit, embedder=embedder, query_vector=query_vector,
                           model=model, date_from=date_from, date_to=date_to,
                           diagnostics=diagnostics,
                           weights=(settings['weight_vector'], settings['weight_keyword']))
    elapsed = (time.monotonic() - started) * 1000
    details = {'elapsed_ms': round(elapsed, 1), 'count': len(results),
               'ids': [item['id'] for item in results], **diagnostics}
    return results, details


def search_text(db_path, query, limit=8, embedder=None, settings=None, *, query_vector=None,
                model='', date_from='', date_to=''):
    results, details = search_rows(db_path, query, limit, embedder, settings, query_vector=query_vector,
                                   model=model, date_from=date_from, date_to=date_to)
    return render(results), details

def dream_anchors(db, chosen_new, old_mems, chosen_auto, sources, anchor_limit, completed):
    """Prefer the current stage's verified words; keep the existing fallback when they don't find a match."""
    from veil.brain.learned_evidence import _lexical_tokens

    matched = {}
    if sources and db:
        old_by_id = {m['id']: m for m in old_mems}
        for source in sources.values():
            try:
                rows, _ = search_rows(db, source['text'], limit=anchor_limit + len(chosen_new))
            except (OSError, sqlite3.Error):
                break  # the fallback below still works from the already-read snapshot
            for row in rows:
                if row['id'] in old_by_id:
                    matched.setdefault(row['id'], old_by_id[row['id']])
            if len(matched) >= anchor_limit:
                break
    # Build relevance set to select historical anchors that connect to the new batch.
    new_tokens = set()
    linked_ids = set()
    linked_events = set()
    for mem in chosen_new:
        new_tokens.update(_lexical_tokens(mem['title'] + ' ' + mem['body'][:240] + ' ' + mem['why_remembered']))
        linked_ids.update(mem.get('links') or ())
        linked_events.update(mem.get('candidate_links') or ())
    for auto in chosen_auto:
        new_tokens.update(_lexical_tokens(auto['decision'] + ' ' + auto['focus']))

    def anchor_score(mem):
        score = 0.0
        if mem['id'] in linked_ids or mem['event_id'] in linked_events:
            score += 10.0
        toks = _lexical_tokens(mem['title'] + ' ' + mem['body'][:200] + ' ' + mem['why_remembered'])
        overlap = len(toks & new_tokens)
        score += min(8.0, float(overlap) * 1.2)
        if mem['importance'] >= 7 or mem['pinned']:
            score += 2.0
        return score

    old_scored = [(anchor_score(m), m) for m in old_mems]
    old_scored = [pair for pair in old_scored if pair[0] >= 2.0]
    old_scored.sort(key=lambda pair: (-pair[0], -pair[1]['importance'], pair[1]['id']))
    chosen_anchors = [m for _, m in old_scored[:anchor_limit]]
    # Reserve a small rotating window for quiet open events. Age only decides what
    # the model sees; it never decides whether an event is finished.
    quiet = sorted((m for m in old_mems if m.get('event_status') in ('open', 'uncertain')),
                   key=lambda m: (m['last_active'] or m['created'], m['id']))
    window = []
    if quiet and anchor_limit:
        start = completed % len(quiet)
        window = [quiet[(start + i) % len(quiet)] for i in range(min(2, max(1, anchor_limit - 1), len(quiet)))]
    # Even on a sourced night, leave room for quiet events to get their turn.
    hits = list(matched.values())
    ordered = hits[:anchor_limit - len(window)] + window + chosen_anchors + hits
    return list({m['id']: m for m in ordered}.values())[:anchor_limit]


def cosine(a, b, *, query_norm=None):
    if not a or len(a) != len(b):
        # A different size means a different embedding model; scoring it 0 would silently drop every memory.
        raise ValueError('embedding sizes differ')
    dot = sum(map(mul, a, b))
    na = math.sqrt(sum(map(mul, a, a))) if query_norm is None else query_norm
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class QueryEmbedder:
    """One small embeddings call with the memory provider's own key; the text is not stored."""

    def __init__(self, cfg, budget, *, timeout=20):
        from veil.core.model_client import CONNECTION_KEEPALIVE_SECONDS
        self._cfg, self.budget = cfg, budget
        self.base_url, self.model = cfg.memory.get('base_url'), cfg.memory.get('model')
        if not self.base_url or not self.model:
            raise RequestNotSent('embedding route is not configured')
        self.api_key, self.timeout = self._key(cfg), timeout
        self.keepalive_seconds = CONNECTION_KEEPALIVE_SECONDS
        self._client = None
        self._client_lock = threading.Lock()

    @staticmethod
    def _key(cfg):
        from dotenv import dotenv_values
        from veil.core.runtime_env import env_file
        key = dotenv_values(env_file(cfg), interpolate=False, encoding='utf-8-sig').get('EMBED_API_KEY')
        if not key or not key.strip():
            raise RequestNotSent('missing EMBED_API_KEY')
        return key.strip()

    def _ensure_client(self):
        with self._client_lock:
            key = self._key(self._cfg)
            if self._client is not None and key != self.api_key:
                self._client = self._client.with_options(api_key=key)
                self.api_key = key
            if self._client is None:
                self.api_key = key
                try:
                    from openai import OpenAI
                    from veil.core.model_client import connection_pool
                    self._client = OpenAI(api_key=self.api_key, base_url=self.base_url,
                                          timeout=self.timeout, max_retries=0,
                                          http_client=connection_pool(self.timeout, self.keepalive_seconds))
                except Exception as exc:
                    raise RequestNotSent('Embedding client could not start.') from exc
            return self._client

    def embed(self, text):
        text = text[:4000]
        rate = Decimal(str(self._cfg.memory['input_cny_per_million']))
        budget = self.budget
        reservation = budget.estimate(self._cfg.id, self.model, max(512, len(text.encode('utf-8'))), rate)
        tokens = None
        try:
            client = self._ensure_client()
            budget.mark_dispatched(reservation[0])
        except BaseException:
            budget.release_not_sent(reservation[0], accounting='embedding-not-sent')
            raise
        try:
            response = client.embeddings.create(model=self.model, input=text)
            used = getattr(getattr(response, 'usage', None), 'prompt_tokens', None)
            if type(used) is int and used > 0:
                tokens = used
        except RequestNotSent:
            budget.release_not_sent(reservation[0], accounting='embedding-not-sent')
            raise
        except BaseException:
            budget.settle_estimate(reservation, accounting='embedding-estimate')
            raise
        budget.settle_estimate(reservation, accounting='embedding-usage' if tokens else 'embedding-estimate',
                               settled_amount=Decimal(tokens) * rate / 1_000_000 if tokens else None,
                               usage_tokens=tokens, tolerate_over_bound=True)
        vector = list(response.data[0].embedding)
        if not vector:
            raise ValueError('empty embedding')
        return vector

    def ping(self):
        """Open or reuse the pooled connection with a free model listing; no embedding is requested.

        The judge and the argument parser both need the same host later in the turn, so keeping this
        socket warm is what saves the handshake. An error response still proves the socket is up;
        only a connection failure matters and the caller ignores that too."""
        try:
            client = self._ensure_client()
        except Exception:
            return
        try:
            from veil.core.model_client import CONNECTION_WARM_TIMEOUT_SECONDS
            client.models.list(timeout=CONNECTION_WARM_TIMEOUT_SECONDS)
        except Exception:
            pass

    def close(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
