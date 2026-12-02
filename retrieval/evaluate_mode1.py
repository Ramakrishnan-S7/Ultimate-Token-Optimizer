"""Reproducible retrieval, selection, and argument evaluation for Mode 1."""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from gateway.mcp_pool import _synthetic_tools
from retrieval.argument_processor import ArgumentProcessor
from retrieval.decision import ToolDecisionEngine
from retrieval.embeddings import make_embedding_provider
from retrieval.reranker import make_cross_encoder_reranker
from retrieval.tool_index import BM25Index, HybridIndex
from retrieval.tool_specs import load_tool_specs


_DEFAULT_CASES = Path(__file__).with_name("evaluation_cases.json")
_SCORE_THRESHOLDS = (0.3, 0.5, 0.6, 0.8)
_MARGIN_THRESHOLDS = (0.0, 0.05, 0.1, 0.15, 0.2, 0.3)


def _synthetic_specs():
    records = []
    for server_id, tags in (
        ("web_search", ["search", "read", "external"]),
        ("filesystem", ["filesystem", "read", "write"]),
        ("database", ["database", "read", "write"]),
        ("communication", ["communication", "write", "external"]),
    ):
        records.extend(
            {**tool, "server_id": server_id}
            for tool in _synthetic_tools(server_id, tags)
        )
    return load_tool_specs(records)


def _build_index(
    specs,
    mode: str,
    cache_path: str,
):
    if mode == "bm25":
        return BM25Index(specs)
    if mode not in {"hybrid", "cascade"}:
        raise ValueError(f"Unknown retrieval mode: {mode}")

    provider, embedder = make_embedding_provider("local")
    if embedder is None:
        raise RuntimeError("Local embedding provider is not installed")
    reranker = (
        make_cross_encoder_reranker("cross-encoder/ms-marco-MiniLM-L-6-v2")
        if mode == "cascade"
        else None
    )
    return HybridIndex(
        specs,
        embedding_option=provider,
        cache_path=cache_path,
        embedder=embedder,
        reranker=reranker,
    )


def evaluate_cases(
    cases: list[dict[str, Any]],
    mode: str = "bm25",
    k: int = 5,
) -> dict[str, Any]:
    if k < 1:
        raise ValueError("k must be at least 1")
    specs = _synthetic_specs()
    retrieval_hits = 0
    recall_hits = 0
    direct_count = 0
    fallback_count = 0
    clarification_count = 0
    expected_decision_hits = 0
    expected_argument_count = 0
    argument_hits = 0
    latencies: list[float] = []
    tool_index = {tool.name: tool for tool in specs}
    processor = ArgumentProcessor()
    selector = ToolDecisionEngine()

    with tempfile.TemporaryDirectory() as temp_dir:
        index = _build_index(specs, mode, str(Path(temp_dir) / "embeddings.json"))
        for case in cases:
            query = str(case.get("task", ""))
            start = time.perf_counter()
            candidates = index.find_tools(query, k=k)
            latencies.append((time.perf_counter() - start) * 1000)

            expected_tool = case.get("expected_tool")
            names = [tool.name for tool in candidates]
            retrieval_hits += int(bool(names) and names[0] == expected_tool)
            recall_hits += int(expected_tool in names) if expected_tool else 0
            expected_arguments = case.get("expected_arguments")
            if expected_arguments is not None:
                expected_argument_count += 1

            selection = selector.decide(query, candidates)
            if selection.decision == "DIRECT_EXECUTION":
                selected = selection.selected_tool
                arguments = processor.process(query, selected)
                if arguments.status == "ready":
                    direct_count += 1
                    if expected_arguments is not None:
                        argument_hits += int(arguments.arguments == expected_arguments)
                else:
                    clarification_count += 1
            elif selection.decision == "CLARIFICATION":
                clarification_count += 1
            else:
                fallback_count += 1

            expected_decision = case.get("expected_decision")
            if expected_decision is not None:
                actual_decision = selection.decision
                if (
                    actual_decision == "DIRECT_EXECUTION"
                    and selection.selected_tool is not None
                    and processor.process(query, selection.selected_tool).status != "ready"
                ):
                    actual_decision = "CLARIFICATION"
                expected_decision_hits += int(actual_decision == expected_decision)

    case_count = len(cases)
    expected_tools = sum("expected_tool" in case for case in cases)
    return {
        "mode": mode,
        "case_count": case_count,
        "retrieval_top1_accuracy": retrieval_hits / expected_tools if expected_tools else 0.0,
        "retrieval_recall_at_k": recall_hits / expected_tools if expected_tools else 0.0,
        "decision_accuracy": (
            expected_decision_hits
            / sum("expected_decision" in case for case in cases)
            if any("expected_decision" in case for case in cases)
            else 0.0
        ),
        "argument_exact_match_accuracy": (
            argument_hits / expected_argument_count if expected_argument_count else 0.0
        ),
        "direct_execution_count": direct_count,
        "agent_fallback_count": fallback_count,
        "clarification_count": clarification_count,
        "estimated_hosted_llm_calls": fallback_count,
        "average_retrieval_latency_ms": (
            sum(latencies) / len(latencies) if latencies else 0.0
        ),
        "retrieval_latencies_ms": [round(value, 3) for value in latencies],
    }


def tune_thresholds(cases: list[dict[str, Any]], mode: str = "bm25") -> dict[str, float | int]:
    """Choose the most direct coverage with no incorrect direct selections."""
    specs = _synthetic_specs()
    with tempfile.TemporaryDirectory() as temp_dir:
        index = _build_index(specs, mode, str(Path(temp_dir) / "embeddings.json"))
        ranked_cases = [
            (
                case,
                index.find_tools(str(case.get("task", "")), k=5),
            )
            for case in cases
        ]

    best: tuple[int, float, float] | None = None
    for min_score in _SCORE_THRESHOLDS:
        for min_margin in _MARGIN_THRESHOLDS:
            direct_count = 0
            incorrect_direct = 0
            for case, candidates in ranked_cases:
                decision = ToolDecisionEngine(
                    min_score=min_score,
                    min_margin=min_margin,
                ).decide(str(case.get("task", "")), candidates)
                actual = decision.decision
                if actual == "DIRECT_EXECUTION" and decision.selected_tool is not None:
                    args = ArgumentProcessor().process(
                        str(case.get("task", "")),
                        decision.selected_tool,
                    )
                    if args.status != "ready":
                        actual = "CLARIFICATION"
                if actual != "DIRECT_EXECUTION":
                    continue
                direct_count += 1
                expected = case.get("expected_tool")
                if (
                    expected is None
                    or decision.selected_tool is None
                    or decision.selected_tool.name != expected
                    or case.get("expected_decision") != "DIRECT_EXECUTION"
                ):
                    incorrect_direct += 1
            if incorrect_direct == 0:
                candidate = (direct_count, min_score, min_margin)
                if best is None or candidate[0] > best[0]:
                    best = candidate
    if best is None:
        raise RuntimeError("No tested thresholds avoided incorrect direct selections")
    return {
        "minimum_score": best[1],
        "minimum_margin": best[2],
        "direct_coverage": best[0],
        "cases": len(cases),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", default=str(_DEFAULT_CASES))
    parser.add_argument("--modes", default="bm25,hybrid,cascade")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--tune-thresholds", action="store_true")
    args = parser.parse_args()
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    modes = [mode.strip() for mode in args.modes.split(",") if mode.strip()]

    reports = [evaluate_cases(cases, mode, args.k) for mode in modes]
    output: dict[str, Any] = {"results": reports}
    if args.tune_thresholds:
        output["threshold_tuning"] = {
            mode: tune_thresholds(cases, mode)
            for mode in modes
        }
    print(json.dumps(output, sort_keys=True))


if __name__ == "__main__":
    main()
