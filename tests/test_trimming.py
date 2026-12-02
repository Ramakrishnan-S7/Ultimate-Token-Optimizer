"""Tests for output trimming."""

from trimming import trim_result


def test_projects_fields_and_reports_removed_fields():
    result = trim_result(
        "run_query",
        {
            "rows": [{"amount": 100, "secret": "omit"}],
            "row_count": 1,
            "total_amount": 82400,
            "internal_only": "remove",
        },
        "show purchases",
    )

    assert result.result_id
    assert result.source == "internal"
    assert "internal_only" in result.removed
    assert "row_count" in result.data
    assert "secret" not in str(result.data)


def test_reduces_large_list_and_ranks_by_task():
    result = trim_result(
        "search_web",
        {
            "results": [
                {"title": "Weather today", "snippet": "Sunny"},
                {"title": "Python AI guide", "snippet": "Python machine learning"},
                {"title": "Python tutorial", "snippet": "Learn Python"},
                {"title": "Cooking recipes", "snippet": "Pasta"},
                {"title": "Sports scores", "snippet": "Football"},
                {"title": "Travel guide", "snippet": "Flights"},
            ]
        },
        "python tutorial",
    )

    assert result.data["results"][0]["title"]["value"] == "Python tutorial"
    assert result.data["results"][0]["title"]["untrusted"] is True
    assert "1 lower-ranked item(s)" in result.removed
    assert "retrieve omitted data" in result.summary


def test_compacts_nulls_and_never_silently_drops_data():
    result = trim_result(
        "read_file",
        {"path": "/tmp/a.txt", "content": "hello", "extra": None},
        "read file",
    )

    assert "extra" not in result.data
    assert "null" in result.removed
    assert "trimmed" in result.summary


def test_summary_includes_available_total():
    result = trim_result(
        "run_query",
        {"row_count": 143, "total_amount": 82400, "rows": []},
        "show totals",
    )

    assert "showing compacted result" in result.summary
    assert "total_amount=82400" in result.summary
