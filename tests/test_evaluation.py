"""Tests for retrieval evaluation."""

from retrieval.evaluate import evaluate


def test_evaluation_reports_top1_and_topk_hits():
    tools = [
        {
            "name": "search_web",
            "description": "Search the web for recent news",
            "input_schema": {"query": "string"},
            "server_id": "web_search",
        },
        {
            "name": "run_query",
            "description": "Execute SQL and return database rows",
            "input_schema": {"sql": "string"},
            "server_id": "database",
        },
    ]
    tasks = [
        {
            "task": "search the web for recent news",
            "expected_tool": "web_search__search_web",
        },
        {
            "task": "execute a SQL query",
            "expected_tool": "database__run_query",
        },
    ]

    report = evaluate(tasks, tools, k=2)

    assert report["task_count"] == 2
    assert report["top1_hits"] == 2
    assert report["topk_hits"] == 2
    assert report["top1_hit_rate"] == 1.0
