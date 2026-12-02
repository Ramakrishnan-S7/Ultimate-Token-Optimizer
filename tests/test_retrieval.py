"""Tests for retrieval tool-spec normalization."""

from retrieval import load_tool_specs
from retrieval.models import ToolSpec
from retrieval.tool_index import BM25Index, HybridIndex, configure_tools, find_tools


def test_loads_gateway_tool_shape_and_namespaces_tools(tmp_path):
    tags = tmp_path / "tool_tags.yaml"
    tags.write_text("tools: {}\n", encoding="utf-8")

    specs = load_tool_specs(
        [
            {
                "name": "search_web",
                "description": "Search the web",
                "input_schema": {"query": "string"},
                "tags": ["search", "read"],
                "server_id": "web_search",
            }
        ],
        tags,
    )

    assert len(specs) == 1
    assert specs[0].name == "web_search__search_web"
    assert specs[0].server == "web_search"
    assert specs[0].params == {"query": "string"}
    assert specs[0].meta == {
        "returns": "many",
        "effect": "read",
        "source": "internal",
    }
    assert "Search the web" in specs[0].text_blob


def test_infers_write_and_external_from_gateway_tags(tmp_path):
    tags = tmp_path / "tool_tags.yaml"
    tags.write_text("tools: {}\n", encoding="utf-8")

    spec = load_tool_specs(
        [
            {
                "name": "send_email",
                "description": "Send an email",
                "input_schema": {},
                "tags": ["communication", "write"],
                "server_tags": ["external"],
                "server_id": "communication",
            }
        ],
        tags,
    )[0]

    assert spec.meta == {"returns": "one", "effect": "write", "source": "external"}


def test_exact_override_wins_over_inferred_defaults(tmp_path):
    tags = tmp_path / "tool_tags.yaml"
    tags.write_text(
        "tools:\n"
        "  filesystem__read_file:\n"
        "    returns: many\n"
        "    effect: write\n"
        "    source: external\n",
        encoding="utf-8",
    )

    spec = load_tool_specs(
        [
            {
                "name": "read_file",
                "description": "Read a file",
                "input_schema": {"path": "string"},
                "server_id": "filesystem",
            }
        ],
        tags,
    )[0]

    assert spec.meta == {"returns": "many", "effect": "write", "source": "external"}


def _retrieval_specs():
    return [
        load_tool_specs(
            [
                {
                    "name": "search_web",
                    "description": "Search the web for recent news",
                    "input_schema": {"query": "string"},
                    "server_id": "web_search",
                },
                {
                    "name": "run_query",
                    "description": "Execute a SQL query and return database rows",
                    "input_schema": {"sql": "string"},
                    "server_id": "database",
                },
                {
                    "name": "send_email",
                    "description": "Send an email to a recipient",
                    "input_schema": {"to": "string", "subject": "string"},
                    "server_id": "communication",
                },
            ]
        )[0],
        load_tool_specs(
            [
                {
                    "name": "run_query",
                    "description": "Execute a SQL query and return database rows",
                    "input_schema": {"sql": "string"},
                    "server_id": "database",
                }
            ]
        )[0],
        load_tool_specs(
            [
                {
                    "name": "send_email",
                    "description": "Send an email to a recipient",
                    "input_schema": {"to": "string", "subject": "string"},
                    "server_id": "communication",
                }
            ]
        )[0],
    ]


def test_bm25_returns_best_exact_match():
    specs = _retrieval_specs()
    index = BM25Index(specs)

    results = index.find_tools("search the web for news")

    assert results
    assert results[0].name == "web_search__search_web"
    assert results[0].score == 1.0


def test_explicit_k_is_respected():
    index = BM25Index(_retrieval_specs())

    results = index.find_tools("database SQL rows", k=2)

    assert 1 <= len(results) <= 2
    assert results[0].name == "database__run_query"


def test_module_find_tools_uses_configured_index():
    configure_tools(_retrieval_specs())

    results = find_tools("send email recipient")

    assert results
    assert results[0].name == "communication__send_email"


def test_hybrid_retrieval_can_use_fake_embeddings(tmp_path):
    def embed(text):
        text = text.lower()
        if "database" in text or "sql" in text:
            return [0.0, 1.0]
        if "search" in text or "news" in text:
            return [1.0, 0.0]
        return [0.5, 0.5]

    index = HybridIndex(
        _retrieval_specs(),
        cache_path=str(tmp_path / "embeddings.json"),
        embedder=embed,
    )

    results = index.find_tools("find news on the web")

    assert results
    assert results[0].name == "web_search__search_web"


def test_embedding_cache_reuses_unchanged_tool(tmp_path):
    calls = []

    def embed(text):
        calls.append(text)
        return [1.0, 0.0] if "search" in text.lower() else [0.0, 1.0]

    cache_path = str(tmp_path / "embeddings.json")
    first = HybridIndex(
        _retrieval_specs(),
        cache_path=cache_path,
        embedder=embed,
    )
    first.find_tools("search news")
    calls_after_first = list(calls)

    second = HybridIndex(
        _retrieval_specs(),
        cache_path=cache_path,
        embedder=embed,
    )
    second.find_tools("search news")

    assert len(calls) == len(calls_after_first) + 1


def test_cross_encoder_reranks_close_hybrid_candidates(tmp_path):
    specs = [
        ToolSpec(
            name="flight_tool_a",
            server="travel",
            description="Find flights by date and destination",
            params={},
        ),
        ToolSpec(
            name="flight_tool_b",
            server="booking",
            description="Find flights by date and destination",
            params={},
        ),
    ]
    rerank_calls = []

    def embed(_text):
        return [1.0, 0.0]

    def rerank(query, documents):
        rerank_calls.append((query, documents))
        return [0.1, 0.9]

    index = HybridIndex(
        specs,
        cache_path=str(tmp_path / "embeddings.json"),
        embedder=embed,
        reranker=rerank,
    )

    results = index.find_tools("find flights by date", k=2)

    assert results[0].name == "flight_tool_b"
    assert len(rerank_calls) == 1
    assert len(rerank_calls[0][1]) == 2


def test_cross_encoder_is_skipped_when_candidate_is_unambiguous(tmp_path):
    specs = [
        ToolSpec(
            name="flight_tool",
            server="travel",
            description="Search flights by departure and destination",
            params={},
        ),
        ToolSpec(
            name="email_tool",
            server="communication",
            description="Send a message to an email recipient",
            params={},
        ),
    ]
    rerank_calls = []

    def embed(text):
        return [1.0, 0.0] if "flight" in text.lower() else [0.0, 1.0]

    def rerank(query, documents):
        rerank_calls.append((query, documents))
        return [0.5] * len(documents)

    index = HybridIndex(
        specs,
        cache_path=str(tmp_path / "embeddings.json"),
        embedder=embed,
        reranker=rerank,
    )

    results = index.find_tools("search flight", k=2)

    assert results[0].name == "flight_tool"
    assert not rerank_calls


def test_cross_encoder_rejects_mismatched_score_count(tmp_path):
    specs = [
        ToolSpec(
            name="flight_tool_a",
            server="travel",
            description="Find flights by date and destination",
            params={},
        ),
        ToolSpec(
            name="flight_tool_b",
            server="booking",
            description="Find flights by date and destination",
            params={},
        ),
    ]
    index = HybridIndex(
        specs,
        cache_path=str(tmp_path / "embeddings.json"),
        embedder=lambda _text: [1.0, 0.0],
        reranker=lambda _query, _documents: [0.5],
    )

    try:
        index.find_tools("find flights by date", k=2)
        assert False, "a score is required for every reranked candidate"
    except ValueError as exc:
        assert "one score per candidate" in str(exc)
