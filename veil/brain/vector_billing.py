"""Vector-request accounting for local Brain writes (G1 S2).

A Brain write is local and free; only an embedding request that is really sent may cost money.
This module owns the reservation/dispatch/settlement identity for those requests so the memory
facade keeps one short call site instead of another giant block.
"""
import json
from decimal import Decimal

from veil.core.agent_types import UserError


class EmbeddingMeter:
    """Count the vector requests a write actually sends, and the usage each one reported."""

    def __init__(self, embedder, fallback_tokens):
        self._inner = embedder
        self._fallback = fallback_tokens
        self.tokens = []
        self.reported_all = True

    def embed(self, text):
        method = getattr(self._inner, 'embed', None)
        try:
            vector = method(text) if callable(method) else self._inner(text)
        except BaseException:
            # The provider may have accepted the request before the failure returned.
            self.tokens.append(self._fallback)
            self.reported_all = False
            raise
        usage = getattr(self._inner, 'usage_tokens', None)
        if type(usage) is int and usage > 0:
            self.tokens.append(usage)
        else:
            self.tokens.append(self._fallback)
            self.reported_all = False
        return vector

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _normal_tokens(args):
    return max(8192, len(json.dumps(args, ensure_ascii=False).encode('utf-8')) + 2048)


def _rate(cfg):
    return Decimal(str(cfg.memory['input_cny_per_million']))


def plan(memory, name, args, *, budget, cfg, authority_path, writes_memory):
    """Reserve a vector request only when one can really be sent.

    Returns (reservation, meter, rate, call_embedder, normal_embedding_amount).  For the
    production Brain path the reservation is unsettled if the embedder is unavailable; for the
    legacy child-process seam the old conservative estimate is kept unchanged.
    """
    reservation = meter = rate = normal_embedding_amount = None
    wants_vector = (name in {'hold', 'breath_search'}
                    or (name == 'trace' and (args.get('content') not in (None, '')
                        or any(args.get(key) for key in
                               ('old_str', 'new_str', 'meaning_append', 'meaning_replace')))))
    raw_embedder = None
    if authority_path and wants_vector and callable(getattr(memory, 'embedder', None)):
        try:
            raw_embedder = memory.embedder()
        except Exception:
            raw_embedder = None  # No key/provider: save locally and retry the index later.
    call_embedder = None
    try:
        if budget is not None and cfg is not None:
            if authority_path and raw_embedder is not None:
                # A Brain write is local; only a vector request that is really sent costs money.
                tokens = _normal_tokens(args)
                rate = _rate(cfg)
                meter = EmbeddingMeter(raw_embedder, tokens)
                try:
                    reservation = budget.estimate(
                        cfg.id, cfg.memory['model'], 12 * tokens, rate)
                except UserError:
                    # 本地正文保存不依赖向量索引：预算不足或向量账本暂时不可用时也要保存，
                    # 索引留待有额度时重试（真正发出请求时才会再记账）。
                    if not writes_memory:
                        raise
                    meter = None
            elif not authority_path and (wants_vector or name == 'dream'):
                # Legacy fake-backend seam: the child process owns the embedding call, so the
                # conservative vector estimate stays exactly as before.
                tokens = _normal_tokens(args)
                rate = _rate(cfg)
                reservation = budget.estimate(
                    cfg.id, cfg.memory['model'], 12 * tokens, rate)
                normal_embedding_amount = Decimal(tokens) * rate / Decimal(1_000_000)
    except Exception:
        # If a later preflight rejects, earlier reservations are known not to have reached the
        # child process and can safely be released.
        if reservation is not None and budget is not None:
            budget.release_estimate(reservation)
        raise
    call_embedder = meter
    if call_embedder is None and raw_embedder is not None and (budget is None or cfg is None):
        call_embedder = raw_embedder
    return reservation, meter, rate, call_embedder, normal_embedding_amount


def _spent(meter, rate, reservation):
    """Actual vector cost, or None when no embedding request left this machine."""
    if meter is None or rate is None or not meter.tokens:
        return None
    spent = sum((Decimal(tokens) * rate / Decimal(1_000_000) for tokens in meter.tokens),
                Decimal(0))
    return min(spent, Decimal(str(reservation[1])))


def _reported_tokens(meter):
    if meter is None or not meter.reported_all or not meter.tokens:
        return None
    total = sum(meter.tokens)
    return total if type(total) is int and total > 0 else None


def settle(budget, reservation, meter, rate, normal_embedding_amount, authority_path):
    """Settle a finished call: local-only releases, sent requests keep their cost."""
    if reservation is None or budget is None:
        return
    if not authority_path:
        budget.settle_estimate(reservation, accounting='embedding-estimate',
                               settled_amount=normal_embedding_amount)
        return
    spent = _spent(meter, rate, reservation)
    if spent is None:
        budget.release_estimate(reservation, accounting='embedding-not-sent')
        return
    budget.settle_estimate(
        reservation,
        accounting='embedding-usage' if meter.reported_all else 'embedding-estimate',
        settled_amount=spent,
        usage_tokens=_reported_tokens(meter))


def settle_failure(budget, reservation, meter, rate, authority_path):
    """Settle a failed call: a sent request with unknown usage keeps the conservative charge."""
    if reservation is None or budget is None:
        return
    if not authority_path:
        # A child-process timeout can happen after the provider accepted a request.
        budget.settle_estimate(reservation, accounting='embedding-estimate')
        return
    spent = _spent(meter, rate, reservation)
    if spent is None:
        budget.release_estimate(reservation, accounting='embedding-not-sent')
    else:
        budget.settle_estimate(reservation, accounting='embedding-estimate',
                               settled_amount=spent)
