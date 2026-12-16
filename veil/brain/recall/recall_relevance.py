"""Embedding client and vector cosine similarity for Brain recall."""
import math
import threading
from threading import local

from veil.core.agent_types import RequestNotSent
from veil.core.model_settings import (CONNECTION_KEEPALIVE_SECONDS, CONNECTION_WARM_TIMEOUT_SECONDS,
                                     connection_pool)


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
                 keepalive_seconds=CONNECTION_KEEPALIVE_SECONDS):
        self.base_url, self.model, self.api_key, self.timeout = base_url, model, api_key, timeout
        self.keepalive_seconds = keepalive_seconds
        self._client = None
        self._client_lock = threading.Lock()
        self._usage = local()

    @classmethod
    def configured(cls, cfg, *, timeout=20):
        key = cls._key(cfg)
        client = cls(cfg.memory['base_url'], cfg.memory['model'], key, timeout=timeout)
        client._cfg = cfg
        return client

    @staticmethod
    def _key(cfg):
        from dotenv import dotenv_values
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
                    self._client = OpenAI(api_key=self.api_key, base_url=self.base_url,
                                          timeout=self.timeout, max_retries=0,
                                          http_client=connection_pool(self.timeout, self.keepalive_seconds))
                except Exception as exc:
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
            client.models.list(timeout=CONNECTION_WARM_TIMEOUT_SECONDS)
        except Exception:
            pass

    def close(self):
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass


def context_text(recent, message, rounds=2, clip=200):
    """The last `rounds` rounds of user/assistant text (assistant side clipped) plus the message."""
    rows = [(m.get('role'), m.get('content')) for m in recent or []
            if m.get('role') in ('user', 'assistant') and isinstance(m.get('content'), str)
            and m.get('content').strip()]
    kept, users = [], 0
    for role, text in reversed(rows):
        kept.append((role, text.strip()[:clip] if role == 'assistant' else text.strip()[:400]))
        if role == 'user':
            users += 1
            if users >= rounds:
                break
    kept.reverse()
    return '\n'.join([t for _, t in kept] + [message])
