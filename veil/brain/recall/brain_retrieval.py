"""Ticket 430 / P1: retrieval from VEIL Brain's own store.

Brain is the only retrieval backend; the recall judge, dedup, cooldown, budget and authoritative
read/write path share this index.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import hashlib
import json
import math
from operator import mul
from pathlib import Path
import re
import sqlite3
import threading
import time

from veil.brain.storage.brain_read import BrainRead
from veil.brain.storage.primitives import lexical_tokens
from veil.core.agent_types import RequestNotSent

RESULT_IDS_MARKER = '=== brain:result-ids ==='
SEARCH_SPARE_HITS = 5
DEFAULTS = {'backend': 'brain', 'weight_vector': 0.65, 'weight_keyword': 0.35, 'stopwords_enabled': False, 'candidate_k': 8}
WORD = re.compile(r'[\u4e00-\u9fffA-Za-z0-9_]')
DATE = re.compile(r'(\d{4})-(\d{2})-(\d{2})')
CHINESE_STOPWORDS = frozenset("""
的 了 是 在 这 那 这个 那个 这些 那些 一个 一种 什么 怎么 怎样 为什么
吗 呢 啊 吧 呀 哦 嗯 哈 嘛 啦 就 都 也 还 又 很 太 更 最 有 会 能 可以 要 想 觉得 知道
已经 一直 还是 但是 因为 所以 如果 然后 而且 只是 就是 真的 有点 一些 事情 时候 感觉 自己 一样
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
    raw, settings = (raw if isinstance(raw, dict) else {}), dict(DEFAULTS)
    for key in ('weight_vector', 'weight_keyword'):
        if type(val := raw.get(key)) in (int, float) and 0 <= float(val) <= 1:
            settings[key] = float(val)
    total = settings['weight_vector'] + settings['weight_keyword']
    if total <= 0:
        settings['weight_vector'], settings['weight_keyword'] = 0.65, 0.35
    else:
        settings['weight_vector'] /= total
        settings['weight_keyword'] /= total
    if type(raw.get('stopwords_enabled')) is bool:
        settings['stopwords_enabled'] = raw['stopwords_enabled']
    if type(ck := raw.get('candidate_k')) is int and 1 <= ck <= 32:
        settings['candidate_k'] = ck
    return settings


def tokenize(text, *, stopwords_enabled=False):
    import jieba
    jieba.setLogLevel(60)
    stopwords = CHINESE_STOPWORDS if stopwords_enabled else ()
    return [p for raw in jieba.lcut(text or '')
            if (p := raw.strip().lower()) and WORD.search(p) and p not in stopwords]


class RecallVector(tuple):
    """One prefetched embedding; its hybrid and judge passes may share scores for one row snapshot."""
    scored = None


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
            rows = [(key, created, imp, title or '', rev) for key, created, imp, title, rev in
                    reader.recall_index_rows()]
            missing = [row[0] for row in rows if not row[4] or (row[0], *row[3:]) not in previous]
            bodies = dict(reader.recall_content(missing)) if missing else {}

        words = []
        for i, (key, created, imp, title, rev) in enumerate(rows):
            if key in bodies:
                body = bodies[key]
                rows[i] = key, created, imp, title, self._body_revision(body, rev)
                words.append(tokenize(f"{title}\n{body or ''}", stopwords_enabled=self.stopwords_enabled))
            else:
                words.append(previous[key, title, rev])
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
        return stored or hashlib.sha256((body or '').encode('utf-8')).hexdigest()

    def _winner_content(self, ranked_rows):
        expected = {r[0]: r[3:] for r in ranked_rows}
        with BrainRead(self.db_path) as reader:
            rows = reader.recall_content(list(expected), verify_revision=True)
            return {k: (t or '', b or '') for k, t, b, rev in rows if expected[k] == (t or '', self._body_revision(b, rev))}

    def _vector_scores(self, query_vector, rows, embedding_model, diag):
        if not query_vector or not rows:
            return {}
        shared = isinstance(query_vector, RecallVector)
        if shared and (prev := query_vector.scored) and prev[0] is rows and prev[1] == embedding_model:
            diag['skipped_dim'] = prev[3]
            return prev[2]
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
        if shared:
            query_vector.scored = rows, embedding_model, scores, diag['skipped_dim']
        return scores

    def _keyword_scores(self, bm25, rows, query):
        if bm25 is None or not (tokens := tokenize(query, stopwords_enabled=self.stopwords_enabled)):
            return {}
        scores = {rows[i][0]: float(s) for i, s in enumerate(bm25.get_scores(tokens))}
        if not any(s > 0 for s in scores.values()):
            qset = set(tokens)
            for row, freqs in zip(rows, bm25.doc_freqs):
                if overlap := len(qset.intersection(freqs)):
                    scores[row[0]] = float(overlap)
        return scores

    def search(self, query, limit=8, embedder=None, *, query_vector=None, model='', date_from='', date_to='',
               diagnostics=None, weights=None, _retry=True):
        start_date, end_date = (created_date(date_from) if date_from else ''), (created_date(date_to) if date_to else '')
        if date_from and not start_date:
            raise ValueError('invalid date_from')
        if date_to and not end_date:
            raise ValueError('invalid date_to')
        if start_date and end_date and start_date > end_date:
            raise ValueError('date_from is later than date_to')
        can_embed = False
        if query_vector is None and embedder is not None:
            with self.lock:
                self.refresh()
                can_embed = bool(self.rows and (not model or not self.embedding_model or str(model).strip() == self.embedding_model))
        if can_embed:
            query_vector = (getattr(embedder, 'embed', None) or embedder)(query)
        with self.lock:
            self.refresh()
            all_rows, bm25, embedding_model = self.rows, self.bm25, self.embedding_model
            mismatch = bool(model and embedding_model and str(model).strip() != embedding_model)
        diag = diagnostics if isinstance(diagnostics, dict) else {}
        diag.update(model_mismatch=mismatch, skipped_dim=0, skipped_created=0, date_filtered=0,
                    embedding_model=embedding_model, keyword_only=False)
        if not all_rows:
            diag.update(count=0, keyword_only=bool(query_vector is None and embedder is None),
                        stopwords_enabled=self.stopwords_enabled, candidate_k=int(limit))
            return []
        keyword_scores, rows = self._keyword_scores(bm25, all_rows, query), all_rows
        if start_date or end_date:
            kept = []
            for row in rows:
                if not (when := created_date(row[1])):
                    diag['skipped_created'] += 1
                elif (start_date and when < start_date) or (end_date and when > end_date):
                    diag['date_filtered'] += 1
                else:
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
        vw, kw = weights or (self.weight_vector, self.weight_keyword)
        if query_vector is None:
            vw, kw = 0.0, kw or 1.0
        scored = []
        for row in rows:
            mid = row[0]
            score = vw * vector_scores.get(mid, 0.0) / vector_top + kw * keyword_scores.get(mid, 0.0) / keyword_top
            if score <= 0:
                continue
            try:
                imp = int(row[2] or 5)
            except (TypeError, ValueError):
                imp = 5
            scored.append((score + min(0.05, max(0.0, (imp - 5) * 0.01)), mid, row))
        scored.sort(key=lambda it: (-it[0], it[1]))
        winners = scored[:limit]
        content = self._winner_content([r for _, _, r in winners]) if winners else {}
        if len(content) != len(winners) and _retry:
            self.refresh(force=True)
            return self.search(query, limit, query_vector=original_vector, model=model, date_from=date_from,
                               date_to=date_to, diagnostics=diag, weights=weights, _retry=False)
        result = [{'id': k, 'title': content[k][0], 'body': content[k][1], 'created': cr or '', 'importance': imp, 'score': round(s, 6)}
                  for s, k, (_, cr, imp, *_) in winners if k in content]
        diag.update(count=len(result), keyword_only=bool(query_vector is None),
                    stopwords_enabled=self.stopwords_enabled, candidate_k=int(limit))
        return result

    def association_candidate(self, rng, excluded):
        """Offer one non-search memory from the same visible, revision-checked index."""
        with self.lock:
            self.refresh()
            choices = [row for row in self.rows if row[0] not in excluded]
            if not choices:
                return []
            row = rng.choice(choices)
        if not (content := self._winner_content([row])).get(row[0]):
            return []
        title, body = content[row[0]]
        return [(row[0], format_hit({'id': row[0], 'title': title, 'body': body}))]

    def vector_candidates(self, query_vector, *, model='', limit=8, excluded=(), diagnostics=None, _retry=True):
        diag = diagnostics if isinstance(diagnostics, dict) else {}
        diag.update(skipped_dim=0, skipped_model=False)
        if not query_vector:
            return []
        with self.lock:
            self.refresh()
            rows, embedding_model = self.rows, self.embedding_model
            if not rows:
                return []
            if model and embedding_model and str(model).strip() != embedding_model:
                diag.update(skipped_model=True, stored_model=embedding_model, current_model=str(model).strip())
                return []
        scores, taken = self._vector_scores(query_vector, rows, embedding_model, diag), set(excluded)
        ranked = sorted(((s, k) for k, s in scores.items() if k not in taken), reverse=True)
        keys = [k for _, k in ranked[:min(limit, 30)]] if limit > 0 else []
        winners = set(keys)
        content = self._winner_content([r for r in rows if r[0] in winners]) if winners else {}
        if len(content) != len(keys) and _retry:
            self.refresh(force=True)
            return self.vector_candidates(query_vector, model=model, limit=limit, excluded=taken, diagnostics=diag, _retry=False)
        return [(k, f'[bucket_id:{k}]\n{content[k][1].strip()}') for k in keys if k in content]


_INDICES, _INDEX_LOCK = {}, threading.Lock()


def get_index(db_path, settings):
    stopwords = bool(settings.get('stopwords_enabled', False))
    key = (Path(db_path).resolve(), stopwords)
    with _INDEX_LOCK:
        if (index := _INDICES.get(key)) is None:
            index = _INDICES[key] = BrainIndex(db_path, stopwords_enabled=stopwords)
            while len(_INDICES) > 32:
                _INDICES.pop(next(iter(_INDICES)))
    return index


def format_hit(item):
    return f"[bucket_id:{item['id']}] {item['title']}\n{item['body']}"


def render(results):
    if not results:
        return ''
    ids = json.dumps({'bucket_ids': [it['id'] for it in results]}, ensure_ascii=False)
    return '\n\n'.join(format_hit(it) for it in results) + f'\n\n{RESULT_IDS_MARKER}\n```json\n{ids}\n```'


def search_rows(db_path, query, limit=8, embedder=None, settings=None, *, query_vector=None, model='', date_from='', date_to=''):
    settings, started, diagnostics = settings or DEFAULTS, time.monotonic(), {}
    results = get_index(db_path, settings).search(
        query, limit=limit, embedder=embedder, query_vector=query_vector, model=model, date_from=date_from,
        date_to=date_to, diagnostics=diagnostics, weights=(settings['weight_vector'], settings['weight_keyword']))
    return results, {'elapsed_ms': round((time.monotonic() - started) * 1000, 1), 'count': len(results),
                     'ids': [it['id'] for it in results], **diagnostics}


def search_text(db_path, query, limit=8, embedder=None, settings=None, *, query_vector=None, model='', date_from='', date_to=''):
    results, details = search_rows(db_path, query, limit, embedder, settings, query_vector=query_vector,
                                   model=model, date_from=date_from, date_to=date_to)
    return render(results), details


def active_search(db_path, query, limit=8, embedder=None, *, memory_cfg=None, settings=None,
                  model='', date_from='', date_to='', rows=True):
    cfg = memory_cfg if isinstance(memory_cfg, dict) else {}
    fn = search_rows if rows else search_text
    results, _ = fn(db_path, query, limit=limit, embedder=embedder,
                    settings=settings if settings is not None else load_settings(cfg.get('retrieval')),
                    model=str(model or cfg.get('model') or '').strip(), date_from=date_from, date_to=date_to)
    return results


def dream_anchors(db, chosen_new, old_mems, chosen_auto, sources, anchor_limit, completed):
    matched = {}
    if sources and db:
        old_by_id = {m['id']: m for m in old_mems}
        for source in sources.values():
            try:
                rows, _ = search_rows(db, source['text'], limit=anchor_limit + len(chosen_new))
            except (OSError, sqlite3.Error):
                break
            for row in rows:
                if row['id'] in old_by_id:
                    matched.setdefault(row['id'], old_by_id[row['id']])
            if len(matched) >= anchor_limit:
                break
    new_tokens, linked_ids, linked_events = set(), set(), set()
    for m in chosen_new:
        new_tokens.update(lexical_tokens(f"{m['title']} {m['body'][:240]} {m['why_remembered']}"))
        linked_ids.update(m.get('links') or ())
        linked_events.update(m.get('candidate_links') or ())
    for a in chosen_auto:
        new_tokens.update(lexical_tokens(f"{a['decision']} {a['focus']}"))

    def anchor_score(m):
        toks = lexical_tokens(f"{m['title']} {m['body'][:200]} {m['why_remembered']}")
        return ((10.0 if m['id'] in linked_ids or m['event_id'] in linked_events else 0.0)
                + min(8.0, float(len(toks & new_tokens)) * 1.2)
                + (2.0 if m['importance'] >= 7 or m['pinned'] else 0.0))

    old_scored = sorted(((s, m) for m in old_mems if (s := anchor_score(m)) >= 2.0),
                        key=lambda p: (-p[0], -p[1]['importance'], p[1]['id']))
    chosen_anchors = [m for _, m in old_scored[:anchor_limit]]
    quiet = sorted((m for m in old_mems if m.get('event_status') in ('open', 'uncertain')),
                   key=lambda m: (m['last_active'] or m['created'], m['id']))
    window = ([quiet[(completed % len(quiet) + i) % len(quiet)] for i in range(min(2, max(1, anchor_limit - 1), len(quiet)))]
              if quiet and anchor_limit else [])
    hits = list(matched.values())
    ordered = hits[:anchor_limit - len(window)] + window + chosen_anchors + hits
    return list({m['id']: m for m in ordered}.values())[:anchor_limit]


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

    def ping(self):
        try:
            from veil.core.model_client import CONNECTION_WARM_TIMEOUT_SECONDS
            self._ensure_client().models.list(timeout=CONNECTION_WARM_TIMEOUT_SECONDS)
        except Exception:
            pass

    def close(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
