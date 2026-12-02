"""Tests for deterministic tool selection and safe fallback behavior."""

from retrieval.decision import ToolDecisionEngine
from retrieval.models import ToolSpec


def _tool(name, tags, score, server="server"):
    return ToolSpec(
        name=f"{server}__{name}",
        server=server,
        description=f"{name} capability",
        params={},
        score=score,
        tags=tags,
    )


def test_selects_clear_candidate_when_intent_and_margin_match():
    engine = ToolDecisionEngine(min_score=0.6, min_margin=0.15)
    candidates = [
        _tool("search_web", ["search"], 0.91, "web"),
        _tool("run_query", ["database"], 0.63, "db"),
    ]

    result = engine.decide("Search the web for recent AI news", candidates)

    assert result.decision == "DIRECT_EXECUTION"
    assert result.selected_tool == candidates[0]
    assert result.score_margin == 0.91


def test_close_candidates_fall_back_instead_of_blind_selection():
    engine = ToolDecisionEngine(min_score=0.6, min_margin=0.15)
    candidates = [
        _tool("search_web", ["search"], 0.85, "web"),
        _tool("search_docs", ["search"], 0.80, "docs"),
    ]

    result = engine.decide("Search for deployment instructions", candidates)

    assert result.decision == "AGENT_FALLBACK"
    assert result.selected_tool is None
    assert "too close" in result.reason


def test_generic_ambiguous_request_falls_back():
    engine = ToolDecisionEngine()
    result = engine.decide(
        "Find information about Apple",
        [_tool("search_web", ["search"], 1.0, "web")],
    )

    assert result.decision == "AGENT_FALLBACK"
    assert result.intent is None


def test_denied_tools_are_not_selected_or_returned_as_candidates():
    engine = ToolDecisionEngine()
    denied = _tool("search_web", ["search"], 1.0, "web")

    result = engine.decide(
        "Search the web for a topic",
        [denied],
        denied_tools={denied.name},
    )

    assert result.decision == "AGENT_FALLBACK"
    assert result.candidates == []
    assert "permitted" in result.reason


def test_low_relevance_candidate_falls_back():
    engine = ToolDecisionEngine(min_score=0.6)
    result = engine.decide(
        "Search the web for a topic",
        [_tool("search_web", ["search"], 0.4, "web")],
    )

    assert result.decision == "AGENT_FALLBACK"
    assert "below configured minimum" in result.reason
