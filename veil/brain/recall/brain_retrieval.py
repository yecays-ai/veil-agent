"""Ticket 430 / P1: retrieval from VEIL Brain's own store.

Brain is the only retrieval backend (P3-2); the recall judge, dedup, cooldown, budget and the
authoritative read/write path are unchanged.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
from pathlib import Path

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
        self.vectors = {}
        self._vectors_error = None
        self.bm25 = None
        self.embedding_model = ''

    def _signature(self):
        try:
            stat = self.db_path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def available(self):
        return self.db_path.is_file()

    def _connect(self):
        from veil.brain.storage.brain_read import connect_readonly
        return connect_readonly(self.db_path, row_factory=None)

    def _load(self):
        connection = self._connect()
        try:
            from veil.brain.storage.brain_read import model_recall_rows

            visible = model_recall_rows(
                connection, 'm.id,m.title,m.body,m.created,m.importance,m.bucket,m.type,m.is_tombstone,m.is_deleted')
            vectors = {}
            vectors_error = None
            # P6-S1 G-A14: no hard-coded dimension. The stored length is the vector's real size;
            # compatibility with the current query vector is checked when scoring.
            try:
                for memory_id, dim, blob in connection.execute(
                        'SELECT memory_id, dim, vector FROM vectors'):
                    if blob:
                        import array
                        values = array.array('f')
                        values.frombytes(blob)
                        vectors[memory_id] = values.tolist()
            except sqlite3.Error as exc:
                vectors_error = exc
            try:
                row = connection.execute(
                    "SELECT value FROM meta WHERE key='embedding_model'").fetchone()
                embedding_model = str((row[0] if row else '') or '').strip()
            except sqlite3.OperationalError:
                embedding_model = ''
            from rank_bm25 import BM25Okapi
            tokenized = [tokenize((row[1] or '') + '\n' + (row[2] or ''),
                                  stopwords_enabled=self.stopwords_enabled) for row in visible]
            bm25 = BM25Okapi(tokenized) if any(tokenized) else None
        finally:
            connection.close()
        # All fields are replaced together so a concurrent reader sees one consistent version.
        self.rows, self.vectors, self.bm25 = visible, vectors, bm25
        self._vectors_error = vectors_error
        self.embedding_model = embedding_model

    def refresh(self, force=False):
        signature = self._signature()
        if signature is None:
            raise FileNotFoundError('brain.db is missing')
        with self.lock:
            if force or signature != self.signature or not self.rows:
                self._load()
                self.signature = signature
        return self

    @staticmethod
    def _vector_scores(query_vector, rows, vectors, model, diag):
        if not query_vector:
            return {}
        shared = isinstance(query_vector, RecallVector)
        previous = query_vector.scored if shared else None
        if previous and previous[0] is rows and previous[1] == model:
            diag['skipped_dim'] = previous[3]
            return previous[2]
        scores = {}
        expected = len(query_vector)
        for row in rows:
            memory_id = row[0]
            vector = vectors.get(memory_id)
            if not vector:
                continue
            if len(vector) != expected:
                diag['skipped_dim'] += 1
                continue
            try:
                scores[memory_id] = max(0.0, cosine(query_vector, vector))
            except (TypeError, ValueError):
                continue
        if shared:
            query_vector.scored = rows, model, scores, diag['skipped_dim']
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
            for row in rows:
                dtokens = set(tokenize((row[1] or '') + '\n' + (row[2] or ''),
                                       stopwords_enabled=self.stopwords_enabled))
                overlap = len(qset & dtokens)
                if overlap:
                    scores[row[0]] = float(overlap)
        return scores

    def search(self, query, limit=8, embedder=None, *, query_vector=None,
               model='', date_from='', date_to='', diagnostics=None, weights=None):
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
        self.refresh()
        with self.lock:
            all_rows, vectors = self.rows, self.vectors
            embedding_model = self.embedding_model
            bm25 = self.bm25
        diag = diagnostics if isinstance(diagnostics, dict) else {}
        diag.update({'model_mismatch': False, 'skipped_dim': 0, 'skipped_created': 0,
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
                when = created_date(row[3])
                if not when:
                    diag['skipped_created'] += 1
                    continue
                if (start_date and when < start_date) or (end_date and when > end_date):
                    diag['date_filtered'] += 1
                    continue
                kept.append(row)
            rows = kept
        if query_vector is None and embedder is not None:
            # Accept either the provider object or a plain embed function: the authority writer
            # needs a callable while this index needs .embed(). Let a provider failure reach
            # Memory.search_candidates so it can fall back and record the diagnostic instead of
            # silently degrading to BM25.
            embed = getattr(embedder, 'embed', None)
            query_vector = (embed or embedder)(query)
        if model and embedding_model and str(model).strip() != embedding_model:
            # Vectors written by a different embedding model must never be compared with this
            # query vector; the keyword channel stays usable and the diagnostic records the cause.
            diag['model_mismatch'] = True
            query_vector = None
        vector_scores = self._vector_scores(query_vector, rows, vectors, model, diag)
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
                importance = int(row[4] or 5)
            except (TypeError, ValueError):
                importance = 5
            score += min(0.05, max(0.0, (importance - 5) * 0.01))
            scored.append((score, memory_id, row))
        scored.sort(key=lambda item: (-item[0], item[1]))
        result = [{'id': memory_id, 'title': row[1] or '', 'body': row[2] or '',
                   'created': row[3] or '', 'importance': row[4], 'score': round(score, 6)}
                  for score, memory_id, row in scored[:limit]]
        diag.update({'count': len(result), 'keyword_only': bool(query_vector is None),
                     'stopwords_enabled': self.stopwords_enabled, 'candidate_k': int(limit)})
        return result

    def vector_candidates(self, query_vector, *, model='', limit=8, excluded=(), diagnostics=None):
        """Top visible memories by vector similarity, reusing the cached BrainIndex."""
        diag = diagnostics if isinstance(diagnostics, dict) else {}
        diag.update({'skipped_dim': 0, 'skipped_model': False})
        if not query_vector:
            return []
        self.refresh()
        with self.lock:
            if self._vectors_error is not None:
                raise self._vectors_error
            rows, vectors = self.rows, self.vectors
            embedding_model = self.embedding_model
        if not rows:
            return []
        if model and embedding_model and str(model).strip() != embedding_model:
            diag.update({'skipped_model': True, 'stored_model': embedding_model,
                         'current_model': str(model).strip()})
            return []
        by_id = {row[0]: row for row in rows}
        scores = self._vector_scores(query_vector, rows, vectors, model, diag)
        ranked = sorted(((score, mid) for mid, score in scores.items()), reverse=True)
        taken = set(excluded)
        found, checked = [], 0
        for _, key in ranked:
            if len(found) >= limit or checked >= 30:
                break
            if key in taken:
                continue
            checked += 1
            body = (by_id[key][2] or '').strip()
            found.append((key, f'[bucket_id:{key}]\n{body}'))
        return found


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


def cosine(a, b):
    if not a or len(a) != len(b):
        # A different size means a different embedding model; scoring it 0 would silently drop every memory.
        raise ValueError('embedding sizes differ')
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class QueryEmbedder:
    """One small embeddings call with the memory provider's own key; the text is not stored."""

    def __init__(self, base_url, model, api_key, timeout=20,
                 keepalive_seconds=None):
        from veil.core.model_client import CONNECTION_KEEPALIVE_SECONDS
        self.base_url, self.model, self.api_key, self.timeout = base_url, model, api_key, timeout
        self.keepalive_seconds = CONNECTION_KEEPALIVE_SECONDS if keepalive_seconds is None else keepalive_seconds
        self._client = None
        self._client_lock = threading.Lock()
        self._usage = threading.local()

    @classmethod
    def configured(cls, cfg, *, timeout=20):
        key = cls._key(cfg)
        client = cls(cfg.memory['base_url'], cfg.memory['model'], key, timeout=timeout)
        client._cfg = cfg
        return client

    @staticmethod
    def _key(cfg):
        from dotenv import dotenv_values
        from veil.core.agent_types import RequestNotSent
        from veil.core.runtime_env import env_file
        key = dotenv_values(env_file(cfg), interpolate=False, encoding='utf-8-sig').get('EMBED_API_KEY')
        if not key or not key.strip():
            raise RequestNotSent('missing EMBED_API_KEY')
        return key.strip()

    @property
    def usage_tokens(self):
        return getattr(self._usage, 'tokens', None)

    def _ensure_client(self):
        with self._client_lock:
            key = self._key(self._cfg) if hasattr(self, '_cfg') else self.api_key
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
                    from veil.core.agent_types import RequestNotSent
                    raise RequestNotSent('Embedding client could not start.') from exc
            return self._client

    def embed(self, text):
        self._usage.tokens = None
        client = self._ensure_client()
        response = client.embeddings.create(model=self.model, input=text[:4000])
        usage = getattr(response, 'usage', None)
        prompt_tokens = getattr(usage, 'prompt_tokens', None)
        # This request always sends non-empty text, so zero tokens is an impossible report.
        # Treating it as real usage would release the whole reservation for a paid call.
        if type(prompt_tokens) is int and prompt_tokens > 0:
            self._usage.tokens = prompt_tokens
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
