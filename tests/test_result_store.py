"""Tests for result storage and token metrics."""

import time

from trimming import (
    ResultStore,
    add_metric_hook,
    clear_metric_hooks,
    count_tokens,
    expand,
    trim_result,
)
from trimming.metrics import report_trim_metrics


def test_expand_retrieves_full_raw_result_and_fields():
    raw = {
        "rows": [{"amount": 100}, {"amount": 200}],
        "total_amount": 300,
    }
    result = trim_result("run_query", raw, "show amounts")

    full = expand(result.result_id)

    assert full["rows"] == raw["rows"]
    assert full["total_amount"] == 300
    assert expand(result.result_id, fields=["total_amount"]) == {
        "total_amount": 300
    }


def test_store_expiration_and_optional_sqlite(tmp_path):
    store = ResultStore(
        ttl_seconds=0,
        max_entries=2,
        sqlite_path=tmp_path / "results.sqlite",
    )
    store.put("expired", {"value": 1})
    time.sleep(0.01)

    try:
        store.get("expired")
        assert False, "expired result should not be returned"
    except KeyError:
        pass


def test_external_results_mark_free_text_untrusted():
    result = trim_result(
        "web_search__search_web",
        {"results": [{"title": "Example", "snippet": "Untrusted text"}]},
        "example",
    )

    assert result.source == "external"
    assert result.data["results"][0]["title"]["untrusted"] is True
    assert result.data["results"][0]["title"]["value"] == "Example"


def test_token_count_and_metric_hook():
    clear_metric_hooks()
    captured = []
    add_metric_hook(captured.append)

    before = "one two three"
    after = "one"
    report = report_trim_metrics("search_web", before, after)

    assert count_tokens(before) > count_tokens(after)
    assert report["before_tokens"] > report["after_tokens"]
    assert captured == [report]
    clear_metric_hooks()
