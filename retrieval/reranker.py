"""Local cross-encoder reranking for tool retrieval candidates."""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Callable


ToolReranker = Callable[[str, list[str]], list[float]]


@lru_cache(maxsize=2)
def make_cross_encoder_reranker(model_name: str) -> ToolReranker:
    """Create a cached, lazy local cross-encoder scorer."""
    normalized_name = model_name.strip()
    if not normalized_name:
        raise ValueError("Cross-encoder model name cannot be empty")

    def rerank(query: str, documents: list[str]) -> list[float]:
        if not documents:
            return []
        model = _load_cross_encoder(normalized_name)
        pairs = [[query, document] for document in documents]
        return [float(score) for score in model.predict(pairs)]

    return rerank


@lru_cache(maxsize=2)
def _load_cross_encoder(model_name: str) -> Any:
    try:
        from sentence_transformers import CrossEncoder
    except ImportError as exc:
        raise RuntimeError(
            "Cross-encoder retrieval requires sentence-transformers"
        ) from exc
    return CrossEncoder(model_name)
