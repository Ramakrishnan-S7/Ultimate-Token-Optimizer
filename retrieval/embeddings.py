"""Optional embedding providers and a disk cache for tool descriptions."""

from __future__ import annotations

import hashlib
import json
import math
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable


EmbeddingProvider = Callable[[str], list[float]]


def tool_hash(name: str, description: str) -> str:
    """Stable cache key: the name and description of one tool."""
    payload = f"{name}\n{description}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_length = math.sqrt(sum(a * a for a in left))
    right_length = math.sqrt(sum(b * b for b in right))
    if left_length == 0.0 or right_length == 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (left_length * right_length)))


class EmbeddingCache:
    """JSON disk cache keyed by tool hash and embedding model."""

    def __init__(
        self,
        cache_path: str | Path = "retrieval/.embedding_cache.json",
        provider: str = "local",
    ):
        self.cache_path = Path(cache_path)
        self.provider = provider

    def get_or_create(
        self,
        name: str,
        description: str,
        embed: EmbeddingProvider,
    ) -> list[float] | None:
        key = tool_hash(name, description)
        cache = self._read()
        record_key = f"{self.provider}:{key}"
        cached = cache.get(record_key)
        if isinstance(cached, list) and cached:
            return [float(value) for value in cached]

        try:
            vector = embed(description)
        except (ImportError, RuntimeError, ValueError, OSError):
            return None
        if not vector:
            return None

        cache[record_key] = vector
        self._write(cache)
        return vector

    def _read(self) -> dict[str, Any]:
        if not self.cache_path.exists():
            return {}
        try:
            value = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _write(self, cache: dict[str, Any]) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(
            json.dumps(cache, sort_keys=True),
            encoding="utf-8",
        )


@lru_cache(maxsize=4)
def make_embedding_provider(
    option: str = "local",
) -> tuple[str, EmbeddingProvider | None]:
    """Create a provider, or return None so callers can fall back to BM25."""
    option = option.lower()
    if option == "openai":
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            return "openai", None
        try:
            from openai import OpenAI

            client = OpenAI(api_key=api_key)

            def embed(text: str) -> list[float]:
                response = client.embeddings.create(
                    model=os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small"),
                    input=text,
                )
                return list(response.data[0].embedding)

            return "openai", embed
        except ImportError:
            return "openai", None

    try:
        from sentence_transformers import SentenceTransformer

        model_name = os.getenv(
            "LOCAL_EMBEDDING_MODEL",
            "sentence-transformers/all-MiniLM-L6-v2",
        )
        model = SentenceTransformer(model_name)

        def embed(text: str) -> list[float]:
            vector = model.encode(text, normalize_embeddings=True)
            return vector.tolist()

        return f"local:{model_name}", embed
    except ImportError:
        return "local", None
