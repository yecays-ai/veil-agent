"""Retrieve memory candidates from the local Brain index."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from functools import lru_cache
import math
from operator import mul
from pathlib import Path
import re
import sqlite3
import threading
import time

from veil.brain.storage.brain_read import BrainRead
from veil.brain.storage.primitives import sha256_hex
from veil.core.agent_types import RequestNotSent

DEFAULTS = {'backend': 'brain', 'weight_vector': 0.65, 'weight_keyword': 0.35, 'stopwords_enabled': False, 'candidate_k': 8}
WORD = re.compile(r'[\u4e00-\u9fffA-Za-z0-9_]')
DATE = re.compile(r'(\d{4})-(\d{2})-(\d{2})')
CHINESE_STOPWORDS = frozenset("""
的 了 是 在 这 那 这个 那个 这些 那些 一个 一种 什么 怎么 怎样 为什么
吗 呢 啊 吧 呀 哦 嗯 哈 嘛 啦 就 都 也 还 又 很 太 更 最 有 会 能 可以 要 想 觉得 知道
已经 一直 还是 但是 因为 所以 如果 然后 而且 只是 就是 真的 有点 一些 事情 时候 感觉 自己 一样
""".split())
ENGLISH_STOPWORDS = frozenset("""
a an the and or but if as at by for from in into of on to with about after before
is am are was were be been being do does did have has had can could will would shall should may might
i me my we us our you your he him his she her it its they them their
this that these those here there what which who whom whose when where why how
so then next later else more still also too just very much really well now back again
not no yes yeah yep nope ok okay oh um uh huh hmm wait
go went say said tell told think thought know knew mean meant remember happen happened
""".split())


def created_date(value):
    if not (match := DATE.search(str(value or ''))):
        return ''
    text = '%s-%s-%s' % match.groups()
    try:
        date.fromisoformat(text)
    except ValueError:
        return ''
    return text


def load_settings(raw):
    raw = raw if isinstance(raw, dict) else {}
    settings = dict(DEFAULTS)
    for key in ('weight_vector', 'weight_keyword'):
        val = raw.get(key)
        if type(val) in (int, float) and 0 <= float(val) <= 1:
            settings[key] = float(val)
    total = settings['weight_vector'] + settings['weight_keyword']
    if total <= 0:
        settings['weight_vector'], settings['weight_keyword'] = 0.65, 0.35
    else:
        settings['weight_vector'] /= total
        settings['weight_keyword'] /= total
    if type(raw.get('stopwords_enabled')) is bool:
        settings['stopwords_enabled'] = raw['stopwords_enabled']
    ck = raw.get('candidate_k')
    if type(ck) is int and 1 <= ck <= 32:
        settings['candidate_k'] = ck
    return settings


def tokenize(text, *, stopwords_enabled=False):
    import jieba
    jieba.setLogLevel(60)
    stopwords = CHINESE_STOPWORDS if stopwords_enabled else ()
    return [
        p for raw in jieba.lcut(text or '')
        if (p := raw.strip().lower()) and WORD.search(p) and p not in stopwords
    ]


_FOLLOWUP_NON_ANCHORS = frozenset("""
any better worse getting got update updates doing going
结果 情况 进展 后来 如何 怎么样 怎样 那件事 这件事 怎么回事 啥情况
""".split())
_GREETING_RE = re.compile(
    r'^[\s\W_]*(?:早安|早上好|早呀|早啊|早|午安|中午好|下午好|晚上好|晚安|在吗|在不在|你好|嗨|哈喽|hello|hi|hey|good\s+(?:morning|afternoon|evening|night)|morning|night)[呀啊嘛呢啦哦哈吗\s\W_]*$',
    re.IGNORECASE,
)


def _is_greeting(query):
    return bool(isinstance(query, str) and _GREETING_RE.fullmatch(query.strip()))


def match_terms(query):
    # Treat contractions as their base word, not as fragments such as "didn" or "s".
    query = re.sub(r"(?i)(?:\b(?:ca|wo|sha))?n['’]t\b|['’](?:s|re|ve|ll|d|m)\b", '', query)
    terms = [token for token in tokenize(query, stopwords_enabled=True) if token not in ENGLISH_STOPWORDS]
    return sorted(dict.fromkeys(terms), key=len, reverse=True)


def _topic_terms(query, clues):
    terms = {
        word for word in clues
        if word.isascii() and len(word) > 1 and word not in _FOLLOWUP_NON_ANCHORS
    }
    if re.search(r'[\u4e00-\u9fff]', query):
        from jieba.posseg import cut
        terms.update(
            word for word, tag in cut(query, HMM=False)
            if tag.startswith('n') and word not in CHINESE_STOPWORDS and word not in _FOLLOWUP_NON_ANCHORS
        )
    return terms


def _matches_topic(terms, result):
    # Latin tokens must match words: "end" is not an anchor for "weekend".
    latin = {word for word in terms if word.isascii()}
    other = terms - latin
    for row in result:
        text = (row['title'] + '\n' + row['body']).casefold()
        if any(word in text for word in other) or (latin and latin.intersection(re.findall(r'[a-z0-9_]+', text))):
            return True
    return False


class BrainIndex:
    """Read-only index over brain.db. Reuses unchanged tokens after writes; never writes to it."""

    def __init__(self, db_path, *, weight_vector=0.65, weight_keyword=0.35, stopwords_enabled=False):
        self.db_path, self.weight_vector, self.weight_keyword = Path(db_path), weight_vector, weight_keyword
        self.stopwords_enabled, self.lock = bool(stopwords_enabled), threading.RLock()
        self.signature, self.rows, self.words, self.bm25, self.embedding_model = None, [], [], None, ''

    def _signature(self):
        try:
            st = self.db_path.stat()
        except OSError:
            return None
        # In WAL mode the main file may stay unchanged through multiple commits.
        try:
            wal = self.db_path.with_name(self.db_path.name + '-wal').stat()
        except FileNotFoundError:
            return st.st_ino, st.st_mtime_ns, st.st_size
        return st.st_ino, st.st_mtime_ns, st.st_size, wal.st_ino, wal.st_mtime_ns, wal.st_size

    def _load(self):
        from rank_bm25 import BM25Okapi
        previous = {(row[0], *row[3:]): words for row, words in zip(self.rows, self.words)}
        with BrainRead(self.db_path) as reader:
            reader.connection.execute('BEGIN')
            embedding_model = reader.embedding_model()
            metadata = list(reader.recall_index_rows())
            stories = reader.recall_stories([row[0] for row in metadata])
            rows = [(key, created, imp, title or '', (rev, sha256_hex(stories[key]) if key in stories else None))
                    for key, created, imp, title, rev in metadata]
            missing = [key for key, _, _, title, rev in rows if not rev[0] or (key, title, rev) not in previous]
            bodies = dict(reader.recall_content(missing)) if missing else {}

        words = []
        for i, (key, created, imp, title, rev) in enumerate(rows):
            if key not in bodies:
                words.append(previous[key, title, rev])
                continue
            body = bodies[key] or ''
            rows[i] = key, created, imp, title, (self._body_revision(body, rev[0]), rev[1])
            # Both the original clue and a later correction can lead to the current story.
            story = stories.get(key, '')
            text = body if not story or story in body else body + '\n' + story
            words.append(tokenize(f"{title}\n{text}", stopwords_enabled=self.stopwords_enabled))
        self.rows, self.words, self.bm25, self.embedding_model = (
            rows, words, BM25Okapi(words) if any(words) else None, embedding_model)

    def refresh(self, force=False):
        if (sig := self._signature()) is None:
            raise FileNotFoundError('brain.db is missing')
        with self.lock:
            if force or sig != self.signature:
                self._load()
                self.signature = sig
        return self

    @staticmethod
    def _body_revision(body, stored):
        return stored or sha256_hex(body or '')

    def _winner_content(self, ranked_rows):
        expected = {r[0]: r[3:] for r in ranked_rows}
        with BrainRead(self.db_path) as reader:
            reader.connection.execute('BEGIN')
            stories = reader.recall_stories(list(expected))
            content = {}
            for key, title, body, rev in reader.recall_content(list(expected), verify_revision=True):
                story = stories.get(key)
                revision = (self._body_revision(body, rev), sha256_hex(story) if story else None)
                if expected[key] == (title or '', revision):
                    content[key] = (title or '', story or body or '')
            return content

    def _vector_scores(self, query_vector, rows, embedding_model, diag):
        if not query_vector or not rows:
            return {}
        scores = {}
        try:
            query_norm = math.sqrt(sum(map(mul, query_vector, query_vector)))
        except (TypeError, ValueError):
            return scores
        with BrainRead(self.db_path) as reader:
            reader.connection.execute('BEGIN')
            if reader.embedding_model() != embedding_model:
                return scores
            for key, vector in reader.vector_rows(r[0] for r in rows):
                if len(vector) != len(query_vector):
                    diag['skipped_dim'] += 1
                    continue
                scores[key] = max(0.0, cosine(query_vector, vector, query_norm=query_norm))
        return scores

    def _keyword_scores(self, bm25, rows, tokens, allowed):
        if bm25 is None or not tokens:
            return {}
        # A common term can have negative BM25 weight. It must not erase a semantic hit.
        scores = {row[0]: float(score) for row, score in zip(rows, bm25.get_scores(tokens))
                  if score > 0 and (allowed is None or row[0] in allowed)}
        if scores:
            return scores
        terms = set(tokens)
        return {row[0]: len(hits) for row, freqs in zip(rows, bm25.doc_freqs)
                if (allowed is None or row[0] in allowed) and (hits := terms.intersection(freqs))}

    def can_embed(self, model):
        return bool(self.rows and (not model or not self.embedding_model or str(model).strip() == self.embedding_model))

    @staticmethod
    def _filter_by_date(all_rows, start_date, end_date, diag):
        if not (start_date or end_date):
            return all_rows, None
        kept = []
        for row in all_rows:
            when = created_date(row[1])
            if not when:
                diag['skipped_created'] += 1
            elif (start_date and when < start_date) or (end_date and when > end_date):
                diag['date_filtered'] += 1
            else:
                kept.append(row)
        return kept, {r[0] for r in kept}

    @staticmethod
    def _rank_rows(rows, vector_scores, keyword_scores, vw, kw):
        vector_top = max(vector_scores.values(), default=0.0) or 1.0
        keyword_top = max(keyword_scores.values(), default=0.0) or 1.0
        if not vector_scores:
            vw, kw = 0.0, kw or 1.0
        scored = []
        for row in rows:
            mid = row[0]
            score = (
                vw * vector_scores.get(mid, 0.0) / vector_top
                + kw * keyword_scores.get(mid, 0.0) / keyword_top
            )
            if score > 0:
                scored.append((score, mid, row))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return scored

    def search(
        self,
        query,
        limit=8,
        embedder=None,
        *,
        query_vector=None,
        model='',
        date_from='',
        date_to='',
        previous='',
        diagnostics=None,
        weights=None,
        offset=0,
        _retry=True,
    ):
        start_date = created_date(date_from) if date_from else ''
        end_date = created_date(date_to) if date_to else ''
        if date_from and not start_date:
            raise ValueError('invalid date_from')
        if date_to and not end_date:
            raise ValueError('invalid date_to')
        if start_date and end_date and start_date > end_date:
            raise ValueError('date_from is later than date_to')

        vw, kw = weights or (self.weight_vector, self.weight_keyword)
        if vw and query_vector is None and embedder is not None and self.refresh().can_embed(model):
            query_vector = (getattr(embedder, 'embed', None) or embedder)(query)

        with self.lock:
            self.refresh()
            all_rows = self.rows
            bm25 = self.bm25
            embedding_model = self.embedding_model
            mismatch = bool(model and embedding_model and str(model).strip() != embedding_model)

        diag = diagnostics if isinstance(diagnostics, dict) else {}
        diag.update(
            model_mismatch=mismatch,
            skipped_dim=0,
            skipped_created=0,
            date_filtered=0,
            embedding_model=embedding_model,
            keyword_only=False,
        )
        rows, allowed = self._filter_by_date(all_rows, start_date, end_date, diag)
        tokens = tokenize(query, stopwords_enabled=self.stopwords_enabled)
        keyword_scores = self._keyword_scores(bm25, all_rows, tokens, allowed)

        original_vector = query_vector
        active_vector = None if (mismatch or not vw) else query_vector
        try:
            vector_scores = self._vector_scores(active_vector, rows, embedding_model, diag)
        except (sqlite3.Error, ValueError):
            vector_scores = {}

        scored = self._rank_rows(rows, vector_scores, keyword_scores, vw, kw)
        winners = scored[offset:offset + limit]
        content = self._winner_content([row for _, _, row in winners]) if winners else {}
        if len(content) != len(winners) and _retry:
            self.refresh(force=True)
            return self.search(
                query,
                limit,
                query_vector=original_vector,
                model=model,
                date_from=date_from,
                date_to=date_to,
                previous=previous,
                diagnostics=diag,
                weights=weights,
                offset=offset,
                _retry=False,
            )

        result = [
            {
                'id': key,
                'title': content[key][0],
                'body': content[key][1],
                'created': created or '',
                'importance': importance,
                'score': round(score, 6),
            }
            for score, key, (_, created, importance, *_) in winners
            if key in content
        ]
        # Previous dialogue may supply a follow-up anchor without altering current ranking.
        if previous and bm25 and not _is_greeting(query):
            clues = match_terms(query)
            anchors = _topic_terms(query, clues)
            if not (keyword_scores and _matches_topic(anchors, result)):
                prior = self._keyword_scores(bm25, all_rows, match_terms(previous), allowed)
                if prior:
                    prior_id = diag['previous_candidate'] = max(prior, key=prior.get)
                    competing = not keyword_scores and any(
                        vector_scores.get(row['id'], 0) > vector_scores.get(prior_id, 0) for row in result)
                    # A new clue (including a vector-only action like "take off") is not a confirmed continuation.
                    weak = anchors or (competing and clues)
                    diag['previous_kind'] = 'suggestion' if weak else 'followup'

        diag.update(
            count=len(result),
            keyword_only=not vector_scores,
            stopwords_enabled=self.stopwords_enabled,
            candidate_k=int(limit),
        )
        return result

    def association_candidate(self, rng, excluded):
        """Offer one non-search memory from the same visible, revision-checked index."""
        with self.lock:
            self.refresh()
            choices = [row for row in self.rows if row[0] not in excluded]
            if not choices:
                return []
            row = rng.choice(choices)
        return [row[0]] if row[0] in self._winner_content([row]) else []


@lru_cache(maxsize=32)
def _cached_index(path, stopwords):
    return BrainIndex(path, stopwords_enabled=stopwords)


def get_index(db_path, settings):
    return _cached_index(Path(db_path).resolve(), bool(settings.get('stopwords_enabled', False)))


def format_hit(item):
    return f"[bucket_id:{item['id']}] {item['title']}\n{item['body']}"


def search_rows(db_path, query, limit=8, embedder=None, settings=None, *, previous='', query_vector=None, model='', date_from='', date_to='', offset=0):
    settings, started, diagnostics = settings or DEFAULTS, time.monotonic(), {}
    results = get_index(db_path, settings).search(
        query, limit=limit, embedder=embedder, query_vector=query_vector, model=model, date_from=date_from,
        date_to=date_to, offset=offset, previous=previous, diagnostics=diagnostics, weights=(settings['weight_vector'], settings['weight_keyword']))
    return results, {'elapsed_ms': round((time.monotonic() - started) * 1000, 1), 'count': len(results),
                     'ids': [it['id'] for it in results], **diagnostics}


def cosine(a, b, *, query_norm=None):
    if not a or len(a) != len(b):
        raise ValueError('embedding sizes differ')
    na = math.sqrt(sum(map(mul, a, a))) if query_norm is None else query_norm
    nb = math.sqrt(sum(y * y for y in b))
    return sum(map(mul, a, b)) / (na * nb) if na and nb else 0.0


class QueryEmbedder:
    """One small embeddings call with the memory provider's own key; the text is not stored."""

    def __init__(self, cfg, budget, *, timeout=20):
        from veil.core.model_client import CONNECTION_KEEPALIVE_SECONDS
        self._cfg, self.budget = cfg, budget
        self.base_url, self.model = cfg.memory.get('base_url'), cfg.memory.get('model')
        if not self.base_url or not self.model:
            raise RequestNotSent('embedding route is not configured')
        self.api_key, self.timeout = self._key(cfg), timeout
        self.keepalive_seconds, self._client, self._client_lock = CONNECTION_KEEPALIVE_SECONDS, None, threading.Lock()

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
                self._client, self.api_key = self._client.with_options(api_key=key), key
            if self._client is None:
                self.api_key = key
                try:
                    from openai import OpenAI

                    from veil.core.model_client import connection_pool
                    self._client = OpenAI(api_key=key, base_url=self.base_url, timeout=self.timeout, max_retries=0,
                                          http_client=connection_pool(self.timeout, self.keepalive_seconds))
                except Exception as exc:
                    raise RequestNotSent('Embedding client could not start.') from exc
            return self._client

    def embed(self, text, *, timeout=None):
        text, rate, budget = text[:4000], Decimal(str(self._cfg.memory['input_cny_per_million'])), self.budget
        reservation = budget.estimate(self._cfg.id, self.model, max(512, len(text.encode('utf-8'))), rate)
        tokens = None
        try:
            client = self._ensure_client()
            budget.mark_dispatched(reservation[0])
        except BaseException:
            budget.release_not_sent(reservation[0], accounting='embedding-not-sent')
            raise
        try:
            options = {'timeout': min(self.timeout, timeout)} if timeout else {}
            response = client.embeddings.create(model=self.model, input=text, **options)
            used = getattr(getattr(response, 'usage', None), 'prompt_tokens', None)
            if type(used) is int and used > 0:
                tokens = used
        except BaseException as exc:
            from veil.core.model_client import connection_not_sent
            if isinstance(exc, RequestNotSent) or connection_not_sent(exc):
                budget.release_not_sent(reservation[0], accounting='embedding-not-sent')
                if isinstance(exc, RequestNotSent):
                    raise
                raise RequestNotSent('未能建立向量连接，本次未发送。') from exc
            budget.settle_estimate(reservation, accounting='embedding-estimate')
            raise
        budget.settle_estimate(reservation, accounting='embedding-usage' if tokens else 'embedding-estimate',
                               settled_amount=Decimal(tokens) * rate / 1_000_000 if tokens else None,
                               usage_tokens=tokens, tolerate_over_bound=True)
        vector = list(response.data[0].embedding)
        if not vector:
            raise ValueError('empty embedding')
        return vector

    def close(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
