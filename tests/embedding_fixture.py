"""Offline SDK transport; exercise the production embedding request and its real budget."""
from types import SimpleNamespace
from unittest.mock import patch

from veil.brain.recall.brain_retrieval import QueryEmbedder


def embedding_client(cfg, budget, embed, tokens=None):
    with patch.object(QueryEmbedder, '_key', return_value='fixture-not-a-key'):
        client = QueryEmbedder(cfg, budget)

    def create(*, model, input, timeout=None):
        return SimpleNamespace(data=[SimpleNamespace(embedding=embed(input))],
                               usage=SimpleNamespace(prompt_tokens=tokens))

    client._ensure_client = lambda: SimpleNamespace(embeddings=SimpleNamespace(create=create))
    return client
