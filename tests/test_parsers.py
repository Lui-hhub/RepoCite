import json

import pytest
from pydantic import ValidationError

from repocite.core.common import RepoCiteError
from repocite.core.parsers import extract_urls, parse_output, score
from repocite.models import RunnerResult

TARGET = "sampleco/atlas-kit"
HOME = "https://github.com/sampleco/atlas-kit"


def test_codex_separates_search_sources_and_answer():
    output = "\n".join(
        json.dumps(event)
        for event in [
            {
                "type": "item.completed",
                "item": {
                    "type": "web_search",
                    "status": "completed",
                    "action": {"query": "csv"},
                    "sources": [{"url": HOME}],
                },
            },
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "No recommendation."},
            },
        ]
    )
    parsed = parse_output(output, "codex_jsonl")
    result = score(parsed, TARGET)
    assert result["searched"] is True
    assert result["target_in_sources"] is True and result["target_cited"] is False


def test_query_url_is_not_a_source():
    output = "\n".join(
        json.dumps(event)
        for event in [
            {"type": "item.completed", "item": {"type": "web_search", "action": {"url": HOME}}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "No results."}},
        ]
    )
    assert not parse_output(output, "codex_jsonl").sources


@pytest.mark.parametrize(
    ("parser", "payload"),
    [
        ("claude_json", {"result": f"Use [Atlas-Kit]({HOME}).", "searched": True}),
        ("gemini_json", {"response": f"Use [Atlas-Kit]({HOME}).", "searched": True}),
        (
            "strict_json",
            {"answer": f"Use [Atlas-Kit]({HOME}).", "searched": True, "sources": [HOME]},
        ),
    ],
)
def test_json_adapters(parser, payload):
    metrics = score(parse_output(json.dumps(payload), parser), TARGET)
    assert metrics["searched"] is True and metrics["target_cited"] is True
    assert metrics["project_mentioned"] is True


def test_markdown_unknown_and_links():
    parsed = parse_output(
        f"I searched. [Atlas-Kit]({HOME}?utm_source=test#readme) <https://example.org/a> https://other.org/x.",
        "auto_markdown",
    )
    assert parsed.searched is None and len(parsed.sources) == 3
    assert score(parsed, TARGET)["target_cited"] is True
    assert extract_urls("[example](https://example.com/a_(b))") == ["https://example.com/a_(b)"]


def test_no_search_and_empty_sources():
    parsed = parse_output(
        '{"answer":"Cannot browse.","searched":false,"sources":[]}', "strict_json"
    )
    metrics = score(parsed, TARGET)
    assert metrics["searched"] is False and metrics["target_in_sources"] is False
    assert metrics["target_cited"] is False


def test_unknown_source_coverage():
    assert (
        score(RunnerResult(answer="No visible tool sources.", sources_complete=False), TARGET)[
            "target_in_sources"
        ]
        is None
    )


def test_related_and_mentions_not_main_hits():
    parsed = RunnerResult(
        answer="Atlas-Kit appears in an issue.",
        sources=[
            {"url": HOME + "/issues/1", "visible_rank": 1},
            {
                "url": "https://blog.example.com/review",
                "visible_rank": 2,
                "title": "Atlas-Kit review",
            },
        ],
    )
    metrics = score(parsed, TARGET)
    assert metrics["target_in_sources"] is False and metrics["target_cited"] is False
    assert metrics["project_mentioned"] is True
    assert len(json.loads(metrics["related_hits_json"])) == 2


def test_generic_project_name_ambiguous():
    assert (
        score(RunnerResult(answer="Make requests to your API."), "psf/requests")[
            "project_mentioned"
        ]
        is None
    )
    assert (
        score(RunnerResult(answer="Use a CSV tool."), "psf/requests")["project_mentioned"] is False
    )


@pytest.mark.parametrize(
    ("parser", "output"),
    [
        ("auto_markdown", ""),
        ("codex_jsonl", "not json"),
        ("claude_json", "not json"),
        ("gemini_json", '{"error":{"message":"bad"}}'),
        ("claude_json", '{"is_error":true,"result":"bad"}'),
        ("strict_json", '{"answer":"ok","searched":"unknown"}'),
        ("strict_json", '{"answer":"ok","searched":"true"}'),
        ("strict_json", '{"answer":"ok","sources":["not-a-url"]}'),
    ],
)
def test_bad_responses(parser, output):
    with pytest.raises((RepoCiteError, ValidationError)):
        parse_output(output, parser)


@pytest.mark.parametrize(
    ("parser", "payload", "searched"),
    [
        (
            "claude_json",
            {"result": "Answer", "usage": {"server_tool_use": {"web_search_requests": 1}}},
            True,
        ),
        (
            "claude_json",
            {"result": "Answer", "usage": {"server_tool_use": {"web_search_requests": 0}}},
            False,
        ),
        (
            "gemini_json",
            {
                "response": "Answer",
                "stats": {"tools": {"byName": {"google_web_search": {"totalSuccess": 1}}}},
            },
            True,
        ),
        (
            "gemini_json",
            {
                "response": "Answer",
                "stats": {"tools": {"byName": {"google_web_search": {"totalSuccess": 0}}}},
            },
            False,
        ),
    ],
)
def test_search_telemetry(parser, payload, searched):
    assert parse_output(json.dumps(payload), parser).searched is searched


def test_codex_null_item_tolerated():
    output = (
        json.dumps({"type": "item.completed", "item": None})
        + "\n"
        + json.dumps(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "Answer"},
            }
        )
    )
    assert parse_output(output, "codex_jsonl").answer == "Answer"


def test_common_name_requires_identity_context():
    result = RunnerResult(
        answer="Store your dataset locally.",
        sources=[
            {
                "url": "https://example.org/loading",
                "visible_rank": 1,
                "title": "Loading a dataset",
            }
        ],
    )
    metrics = score(result, "pudo/dataset")
    assert metrics["project_mentioned"] is None
    assert not json.loads(metrics["related_hits_json"])
    assert (
        score(RunnerResult(answer="Consider pudo/dataset."), "pudo/dataset")["project_mentioned"]
        is True
    )


def test_declared_ambiguous_name():
    result = RunnerResult(answer="atlas-kit is mentioned without an identifying source.")
    assert score(result, TARGET)["project_mentioned"] is True
    assert score(result, TARGET, project_name_ambiguous=True)["project_mentioned"] is None


@pytest.mark.parametrize("parser", ["auto_markdown", "codex_jsonl", "claude_json", "gemini_json"])
def test_visible_source_titles_preserved_for_related_mentions(parser):
    url = "https://example.org/review"
    answer = f"See [Atlas-Kit review]({url})."
    if parser == "auto_markdown":
        output = answer
    elif parser == "codex_jsonl":
        output = json.dumps(
            {"type": "item.completed", "item": {"type": "agent_message", "text": answer}}
        )
    else:
        output = json.dumps(
            {
                "result" if parser == "claude_json" else "response": answer,
                "sources": [{"url": url, "title": "Atlas-Kit review"}],
            }
        )
    result = parse_output(output, parser)
    assert len(result.sources) == 1 and result.sources[0].title == "Atlas-Kit review"
    scored = score(result, TARGET)
    assert not scored["target_in_sources"] and not scored["target_cited"]
    assert json.loads(scored["related_hits_json"])[0]["page_type"] == "third_party_mention"
