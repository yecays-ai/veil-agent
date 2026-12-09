"""Ticket 187: relevance check for context-assisted recall.

Ombre's search returns memory ids without a relevance score, and Ombre must not be changed.
For a short message that only makes sense with the last rounds ("try again", "这个呢"), VEIL
asks Ombre with the recent rounds added, then keeps only the candidates whose stored bge-m3
vector is close enough to that same text. Stored vectors are read (never written) from Ombre's
own embeddings.db; only the one query text is embedded with the same provider and model.
"""
import array
import json
import math
import sqlite3
import threading
from threading import local

from veil.core.agent_types import RequestNotSent
from veil.core.model_settings import (CONNECTION_KEEPALIVE_SECONDS, CONNECTION_WARM_TIMEOUT_SECONDS,
                                     connection_pool)
from pathlib import Path


def decode_vector(raw):
    """Ombre stores either float32 bytes or a JSON list; anything else is not a vector."""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        data = bytes(raw)
        if not data or len(data) % 4:
            raise ValueError('bad embedding blob')
        values = array.array('f')
        values.frombytes(data)
        if array.array('H', [1]).tobytes() != b'\x01\x00':  # big-endian host
            values.byteswap()
        return list(values)
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if (isinstance(parsed, list) and parsed
                and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in parsed)):
            return [float(x) for x in parsed]
    raise ValueError('bad embedding')


def cosine(a, b):
    if not a or len(a) != len(b):
        # A different size means a different embedding model; scoring it 0 would silently drop every memory.
        raise ValueError('embedding sizes differ')
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def all_vectors(db_path):
    """Every stored content vector, read-only (ticket 382). A missing database is an error."""
    if not Path(db_path).is_file():
        raise FileNotFoundError('embeddings.db is missing')
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True, timeout=5)
    found = {}
    try:
        for bucket_id, raw in conn.execute('SELECT bucket_id, embedding FROM embeddings'):
            try:
                found[bucket_id] = decode_vector(raw)
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
    finally:
        conn.close()
    return found


class QueryEmbedder:
    """One small embeddings call with the memory provider's own key; the text is not stored."""

    def __init__(self, base_url, model, api_key, timeout=20,
                 keepalive_seconds=CONNECTION_KEEPALIVE_SECONDS):
        self.base_url, self.model, self.api_key, self.timeout = base_url, model, api_key, timeout
        self.keepalive_seconds = keepalive_seconds
        self._client = None
        self._client_lock = threading.Lock()
        self._usage = local()

    @property
    def usage_tokens(self):
        return getattr(self._usage, 'tokens', None)

    def _ensure_client(self):
        if self._client is not None:
            return self._client
        with self._client_lock:
            if self._client is None:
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
