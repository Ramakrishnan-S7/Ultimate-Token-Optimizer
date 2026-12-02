"""Offline BM25 tool retrieval.

This module deliberately uses only the Python standard library.  Embedding
retrieval can replace or supplement it later without changing find_tools.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Iterable

from retrieval.models import ToolSpec
from retrieval.embeddings import (
    EmbeddingCache,
    cosine_similarity,
    make_embedding_provider,
)
from retrieval.reranker import ToolReranker


_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9]+")
_LOW_CONFIDENCE = 0.08


def _tokenize(text: str) -> list[str]:
    return [token.lower().replace("_", "") for token in _TOKEN_PATTERN.findall(text)]


class BM25Index:
    """Small in-memory BM25 index for normalized ToolSpec records."""

    def __init__(self, specs: Iterable[ToolSpec], k1: float = 1.5, b: float = 0.75):
        self.specs = list(specs)
        self.k1 = k1
        self.b = b
        self._documents = [_tokenize(spec.text_blob) for spec in self.specs]
        self._lengths = [len(document) for document in self._documents]
        self._average_length = (
            sum(self._lengths) / len(self._lengths) if self._lengths else 0.0
        )
        self._document_frequencies: Counter[str] = Counter()
        for document in self._documents:
            self._document_frequencies.update(set(document))

    def find_tools(self, task: str, k: int | None = None) -> list[ToolSpec]:
        """Return ranked tools using dynamic k unless k is explicitly provided."""
        if not task.strip() or not self.specs:
            return []

        query_terms = set(_tokenize(task))
        if not query_terms:
            return []

        raw_scores = [
            self._score(document, document_length, query_terms)
            for document, document_length in zip(self._documents, self._lengths)
        ]
        best_raw = max(raw_scores, default=0.0)
        if best_raw <= 0.0:
            return []

        ranked = []
        for spec, raw_score in zip(self.specs, raw_scores):
            if raw_score <= 0.0:
                continue
            normalized_score = raw_score / best_raw
            ranked.append((normalized_score, spec))
        ranked.sort(key=lambda item: (-item[0], item[1].name))

        top_score = ranked[0][0]
        if top_score < _LOW_CONFIDENCE:
            count = min(3, len(ranked))
            return [self._name_only(spec, score) for score, spec in ranked[:count]]

        if k is not None:
            count = max(0, k)
        elif len(ranked) == 1:
            count = 1
        else:
            second_score = ranked[1][0]
            if top_score > second_score * 1.5:
                count = 1
            elif top_score <= second_score * 1.0:
                count = min(3, len(ranked))
            else:
                count = min(2, len(ranked))

        results = []
        for score, spec in ranked[:count]:
            replacement = ToolSpec(
                name=spec.name,
                server=spec.server,
                description=spec.description,
                params=dict(spec.params),
                score=score,
                meta=dict(spec.meta),
                tags=list(spec.tags),
            )
            results.append(replacement)
        return results

    def _score(
        self,
        document: list[str],
        document_length: int,
        query_terms: set[str],
    ) -> float:
        frequencies = Counter(document)
        score = 0.0
        document_count = len(self.specs)

        for term in query_terms:
            frequency = frequencies.get(term, 0)
            if frequency == 0:
                continue
            document_frequency = self._document_frequencies[term]
            inverse_document_frequency = math.log(
                1.0
                + (document_count - document_frequency + 0.5)
                / (document_frequency + 0.5)
            )
            length_normalization = (
                1.0
                if self._average_length == 0.0
                else 1.0 - self.b + self.b * document_length / self._average_length
            )
            score += inverse_document_frequency * (
                frequency * (self.k1 + 1.0)
                / (frequency + self.k1 * length_normalization)
            )
        return score

    @staticmethod
    def _name_only(spec: ToolSpec, score: float) -> ToolSpec:
        return ToolSpec(
            name=spec.name,
            server=spec.server,
            description="",
            params={},
            score=score,
            meta=dict(spec.meta),
            tags=list(spec.tags),
        )


class HybridIndex:
    """Combine BM25, semantic embeddings, and optional cross-encoder reranking."""

    def __init__(
        self,
        specs: Iterable[ToolSpec],
        embedding_option: str = "local",
        cache_path: str | None = None,
        embedder=None,
        bm25_weight: float = 0.55,
        reranker: ToolReranker | None = None,
        rerank_margin: float = 0.12,
        rerank_candidate_count: int = 10,
    ):
        if not 0.0 <= rerank_margin <= 1.0:
            raise ValueError("rerank_margin must be between 0 and 1")
        if rerank_candidate_count < 2:
            raise ValueError("rerank_candidate_count must be at least 2")

        self.specs = list(specs)
        self.bm25 = BM25Index(self.specs)
        self.embedder = embedder
        self.provider_name = "test"
        if embedder is None:
            self.provider_name, self.embedder = make_embedding_provider(embedding_option)
        self.cache = EmbeddingCache(
            cache_path or "retrieval/.embedding_cache.json",
            provider=self.provider_name,
        )
        self.bm25_weight = bm25_weight
        self.reranker = reranker
        self.rerank_margin = rerank_margin
        self.rerank_candidate_count = rerank_candidate_count

    def find_tools(self, task: str, k: int | None = None) -> list[ToolSpec]:
        if not task.strip() or not self.specs:
            return []

        bm25_scores = self._bm25_scores(task)
        best_bm25 = max(bm25_scores, default=0.0)
        bm25_normalized = [
            score / best_bm25 if best_bm25 > 0.0 else 0.0
            for score in bm25_scores
        ]

        semantic_scores = [0.0] * len(self.specs)
        if self.embedder is not None:
            try:
                query_vector = self.embedder(task)
            except (ImportError, RuntimeError, ValueError, OSError):
                query_vector = None
            if query_vector:
                for index, spec in enumerate(self.specs):
                    tool_vector = self.cache.get_or_create(
                        spec.name,
                        spec.text_blob,
                        self.embedder,
                    )
                    if tool_vector is not None:
                        semantic_scores[index] = max(
                            0.0,
                            cosine_similarity(query_vector, tool_vector),
                        )

        ranked = []
        for spec, bm25_score, semantic_score in zip(
            self.specs,
            bm25_normalized,
            semantic_scores,
        ):
            if self.embedder is None:
                combined = bm25_score
            else:
                combined = (
                    self.bm25_weight * bm25_score
                    + (1.0 - self.bm25_weight) * semantic_score
                )
            if combined > 0.0:
                ranked.append((combined, spec))

        ranked.sort(key=lambda item: (-item[0], item[1].name))
        if not ranked:
            return []

        if (
            self.reranker is not None
            and len(ranked) > 1
            and ranked[0][0] - ranked[1][0] <= self.rerank_margin
        ):
            ranked = self._rerank(task, ranked)

        top_score = ranked[0][0]
        if top_score < _LOW_CONFIDENCE:
            count = min(3, len(ranked))
            return [BM25Index._name_only(spec, score) for score, spec in ranked[:count]]

        if k is not None:
            count = max(0, k)
        elif len(ranked) == 1:
            count = 1
        else:
            second_score = ranked[1][0]
            if top_score > second_score * 1.5:
                count = 1
            elif top_score <= second_score:
                count = min(3, len(ranked))
            else:
                count = min(2, len(ranked))

        results = []
        for score, spec in ranked[:count]:
            results.append(
                ToolSpec(
                    name=spec.name,
                    server=spec.server,
                    description=spec.description,
                    params=dict(spec.params),
                    score=score,
                    meta=dict(spec.meta),
                    tags=list(spec.tags),
                )
            )
        return results

    def _rerank(
        self,
        task: str,
        ranked: list[tuple[float, ToolSpec]],
    ) -> list[tuple[float, ToolSpec]]:
        candidates = ranked[:self.rerank_candidate_count]
        cross_scores = self.reranker(
            task,
            [spec.text_blob for _, spec in candidates],
        )
        if len(cross_scores) != len(candidates):
            raise ValueError("Cross-encoder must return one score per candidate")
        if not all(math.isfinite(score) for score in cross_scores):
            raise ValueError("Cross-encoder returned a non-finite score")

        lowest = min(cross_scores)
        highest = max(cross_scores)
        if highest == lowest:
            normalized_scores = [base_score for base_score, _ in candidates]
        else:
            normalized_scores = [
                (score - lowest) / (highest - lowest)
                for score in cross_scores
            ]

        reranked = [
            (
                0.75 * cross_score + 0.25 * base_score,
                spec,
            )
            for (base_score, spec), cross_score in zip(
                candidates,
                normalized_scores,
            )
        ]
        reranked.sort(key=lambda item: (-item[0], item[1].name))
        return reranked

    def _bm25_scores(self, task: str) -> list[float]:
        query_terms = set(_tokenize(task))
        if not query_terms:
            return [0.0] * len(self.specs)
        return [
            self.bm25._score(document, document_length, query_terms)
            for document, document_length in zip(
                self.bm25._documents,
                self.bm25._lengths,
            )
        ]


_default_index: BM25Index | HybridIndex | None = None


def configure_tools(
    specs: Iterable[ToolSpec],
    hybrid: bool = False,
    embedding_option: str = "local",
    cache_path: str | None = None,
    embedder=None,
    reranker: ToolReranker | None = None,
) -> BM25Index | HybridIndex:
    """Configure the module-level index used by ``find_tools``."""
    global _default_index
    _default_index = build_index(
        specs,
        hybrid=hybrid,
        embedding_option=embedding_option,
        cache_path=cache_path,
        embedder=embedder,
        reranker=reranker,
    )
    return _default_index


def build_index(
    specs: Iterable[ToolSpec],
    hybrid: bool = False,
    embedding_option: str = "local",
    cache_path: str | None = None,
    embedder=None,
    reranker: ToolReranker | None = None,
) -> BM25Index | HybridIndex:
    """Build a retrieval index without changing the module-level default."""
    if reranker is not None and not hybrid:
        raise ValueError("Cross-encoder reranking requires hybrid retrieval")
    if hybrid:
        return HybridIndex(
            specs,
            embedding_option=embedding_option,
            cache_path=cache_path,
            embedder=embedder,
            reranker=reranker,
        )
    return BM25Index(specs)


def find_tools(task: str, k: int | None = None) -> list[ToolSpec]:
    """Search the configured tool index; BM25-only and offline."""
    if _default_index is None:
        return []
    return _default_index.find_tools(task, k)
