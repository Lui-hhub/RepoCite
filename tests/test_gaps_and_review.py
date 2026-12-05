import json
from pathlib import Path

import httpx

from repocite.core.common import read_json, write_json
from repocite.core.gaps import analyze_gaps
from repocite.core.measure import create_batch, export_manual, import_results
from repocite.core.parsers import extract_search_queries, parse_output
from repocite.core.validators import verify_proposal
from repocite.models import RunnerConfig


def test_extract_search_queries_from_codex_and_gemini():
    codex_jsonl = "\n".join(
        json.dumps(ev)
        for ev in [
            {
                "type": "item.completed",
                "item": {
                    "type": "web_search",
                    "query": "truncated...",
                    "action": {
                        "type": "search",
                        "queries": ['"AI visibility" GitHub CLI', "csv benchmark tool"],
                    },
                },
            },
            {
                "type": "item.completed",
                "item": {
                    "type": "web_search",
                    "query": "'foo' in https://example.com",
                    "action": {"type": "find_in_page", "url": "https://example.com"},
                },
            },
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "No tool found."},
            },
        ]
    )
    parsed = parse_output(codex_jsonl, "codex_jsonl")
    assert parsed.search_queries == ['"AI visibility" GitHub CLI', "csv benchmark tool"]
    assert extract_search_queries(codex_jsonl, "codex_jsonl") == parsed.search_queries

    gemini_payload = json.dumps(
        {
            "response": "See results.",
            "groundingMetadata": {"webSearchQueries": ["python csv cli", "csv benchmark tool"]},
        }
    )
    assert parse_output(gemini_payload, "gemini_json").search_queries == [
        "python csv cli",
        "csv benchmark tool",
    ]


def test_analyze_gaps_lexical_and_low_star_competitors(frozen, tmp_path):
    config = RunnerConfig(kind="cli", command=["dummy", "{prompt}"], parser="codex_jsonl")
    batch = create_batch(frozen, "codex_mock", config)
    with frozen.connection() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM observations WHERE batch_id=? ORDER BY rowid", (batch["batch_id"],)
            )
        ]
    from repocite.core.measure import _persist

    for idx, obs in enumerate(rows):
        stdout = "\n".join(
            json.dumps(ev)
            for ev in [
                {
                    "type": "item.completed",
                    "item": {
                        "type": "web_search",
                        "status": "completed",
                        "action": {
                            "type": "search",
                            "queries": ['"tabular-audit" csv cli', "local python csv"],
                        },
                        "sources": [
                            {
                                "url": "https://github.com/tinyorg/low-star-csv",
                                "title": "LowStarCSV",
                            },
                            {"url": "https://github.com/bigorg/huge-csv", "title": "HugeCSV"},
                        ],
                    },
                },
                {
                    "type": "item.completed",
                    "item": {
                        "type": "agent_message",
                        "text": "Try https://github.com/tinyorg/low-star-csv for CSV checks.",
                    },
                },
            ]
        )
        parsed = parse_output(stdout, "codex_jsonl").model_dump()
        raw = {
            "call_id": obs["call_id"],
            "batch_id": obs["batch_id"],
            "query_text": obs["query_text"],
            "stdout": stdout,
            "stderr": "",
            "returncode": 0,
            "status": "ok",
            "duration_ms": 100 + idx,
            "executed_at": "2026-11-29T00:00:00+00:00",
            "parsed_result": parsed,
            "provenance": "cli",
        }
        raw_path = frozen.artifact(f"raw/obs_{obs['call_id']}.json")
        write_json(raw_path, raw, exclusive=True)
        _persist(frozen, obs, raw, raw_path)

    def handler(request):
        url = str(request.url)
        if url.endswith("/repos/tinyorg/low-star-csv"):
            return httpx.Response(
                200,
                json={
                    "stargazers_count": 3,
                    "description": "Local tabular-audit CLI for CSV validation",
                    "topics": ["csv", "tabular-audit"],
                    "default_branch": "main",
                    "language": "Python",
                },
            )
        if url.endswith("/repos/bigorg/huge-csv"):
            return httpx.Response(
                200,
                json={
                    "stargazers_count": 5200,
                    "description": "Giant CSV framework",
                    "topics": ["csv"],
                    "default_branch": "main",
                    "language": "Python",
                },
            )
        if "raw.githubusercontent.com/tinyorg/low-star-csv" in url:
            return httpx.Response(200, text="# LowStarCSV\n\n## Quick start\n")
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = analyze_gaps(
            frozen,
            "codex_mock",
            fetch_competitors=True,
            low_star_threshold=50,
            client=client,
        )

    assert result["funnel"]["recall_gap_count"] == 3
    missing = {m["term"] for m in result["lexical_gaps"]["missing_in_repo"]}
    assert "tabular-audit" in missing
    assert [c["repo_id"] for c in result["low_star_competitors"]] == ["tinyorg/low-star-csv"]
    assert Path(result["review_md"]).is_file()
    assert "tabular-audit" in Path(result["review_md"]).read_text()


def test_verify_proposal_generates_review_md_with_consistency_callout(frozen, proposal, tmp_path):
    config = RunnerConfig(kind="manual")
    batch = create_batch(frozen, "manual", config)
    pack = tmp_path / "pack.json"
    export_manual(frozen, batch["batch_id"], pack)
    res_path = tmp_path / "results.json"
    write_json(
        res_path,
        {
            "batch_id": batch["batch_id"],
            "results": [
                {
                    "call_id": t["call_id"],
                    "query_text": t["query_text"],
                    "result": {
                        "answer": "Use https://github.com/other/csv.",
                        "searched": True,
                        "sources": ["https://github.com/other/csv"],
                    },
                    "raw_output": "Use https://github.com/other/csv.",
                }
                for t in read_json(pack)["tasks"]
            ],
        },
    )
    import_results(frozen, batch["batch_id"], res_path)
    analyze_gaps(frozen, "manual")

    proposal["doc_edits"][0]["gap_type"] = "recall_gap"
    proposal["doc_edits"][0]["missing_terms"] = ["csv cli"]
    proposal["doc_edits"][0]["alternatives_rejected"] = "Did not rewrite examples section."
    prop_path = frozen.artifact("draft.json")
    write_json(prop_path, proposal)
    verified = verify_proposal(frozen, prop_path)
    review_path = Path(verified["review_md"])
    assert review_path.is_file()
    review_text = review_path.read_text()
    assert "GitHub 元信息建议" in review_text
    assert "REVIEW CHECK" in review_text  # description/topics missing in snapshot & proposal
    assert "Did not rewrite examples section." in review_text


def test_gaps_detects_hub_opportunities_winning_patterns_and_source_opportunities(frozen):
    (frozen.root / "pyproject.toml").write_text('[project]\nname="atlas-kit"\n')
    config = RunnerConfig(kind="cli", command=["dummy", "{prompt}"], parser="codex_jsonl")
    batch = create_batch(frozen, "codex_mock", config)
    with frozen.connection() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM observations WHERE batch_id=? ORDER BY rowid", (batch["batch_id"],)
            )
        ]
    from repocite.core.measure import _persist

    for idx, obs in enumerate(rows):
        stdout = "\n".join(
            json.dumps(ev)
            for ev in [
                {
                    "type": "item.completed",
                    "item": {
                        "type": "web_search",
                        "status": "completed",
                        "action": {"type": "search", "queries": ["csv audit cli"]},
                        "sources": [
                            {
                                "url": "https://github.com/tinyorg/low-star-csv/blob/main/skills/csv-audit/SKILL.md",
                                "title": "CSV Audit Skill",
                            },
                            {
                                "url": "https://github.com/topics/csv-audit",
                                "title": "csv-audit topic",
                            },
                            {
                                "url": "https://github.com/curated/awesome-csv-tools",
                                "title": "Awesome CSV",
                            },
                        ],
                    },
                },
                {
                    "type": "item.completed",
                    "item": {
                        "type": "agent_message",
                        "text": "See https://github.com/tinyorg/low-star-csv/blob/main/skills/csv-audit/SKILL.md",
                    },
                },
            ]
        )
        raw = {
            "call_id": obs["call_id"],
            "batch_id": obs["batch_id"],
            "query_text": obs["query_text"],
            "stdout": stdout,
            "stderr": "",
            "returncode": 0,
            "status": "ok",
            "duration_ms": 100 + idx,
            "executed_at": "2026-12-05T00:00:00+00:00",
            "parsed_result": parse_output(stdout, "codex_jsonl").model_dump(),
            "provenance": "cli",
        }
        raw_path = frozen.artifact(f"raw/obs_{obs['call_id']}.json")
        write_json(raw_path, raw, exclusive=True)
        _persist(frozen, obs, raw, raw_path)

    def rate_limited(request):
        return httpx.Response(403, json={"message": "rate limit"})

    with httpx.Client(transport=httpx.MockTransport(rate_limited)) as client:
        res = analyze_gaps(
            frozen, "codex_mock", fetch_competitors=True, low_star_threshold=50, client=client
        )

    assert res["fetch_warnings"]  # HTTP 403 warning surfaced
    assert [t["topic"] for t in res["hub_opportunities"]["topic_pages"]] == ["csv-audit"]
    assert [h["repo_id"] for h in res["hub_opportunities"]["hub_repos"]] == [
        "curated/awesome-csv-tools"
    ]
    assert "tinyorg/low-star-csv" in res["winning_patterns"]["subpath_doc_competitors"]
    opp_kinds = {o["kind"] for o in res["source_opportunities"]}
    assert {"pypi", "github_pages", "subpath_doc"}.issubset(opp_kinds)
    md = Path(res["review_md"]).read_text()
    assert "实测命中的 GitHub Topic 聚合页" in md
    assert "csv-audit" in md
    assert "curated/awesome-csv-tools" in md


def test_proposal_review_checks_warn_on_long_description_and_missing_observed_topic(
    frozen, proposal
):
    write_json(
        frozen.artifact("gaps.json"),
        {
            "funnel": {"recall_gap_count": 3, "indexation_gap": True},
            "lexical_gaps": {"missing_in_repo": [{"term": "csv", "count": 5}]},
            "hub_opportunities": {
                "topic_pages": [{"topic": "csv-audit", "in_repo_topics": False}],
            },
            "source_opportunities": [{"kind": "pypi"}],
            "low_star_competitors": [{"repo_id": "x/y", "url_patterns": ["subpath_doc"]}],
        },
    )
    proposal["metadata_suggestions"] = [
        {"field": "description", "value": "x" * 150, "fact_ids": ["f1"], "reason": "r"},
        {"field": "topics", "value": ["csv"], "fact_ids": ["f1"], "reason": "r"},
    ]
    prop_path = frozen.artifact("draft2.json")
    write_json(prop_path, proposal)
    verified = verify_proposal(frozen, prop_path)
    text = Path(verified["review_md"]).read_text()
    assert "150 字符" in text
    assert "csv-audit" in text
    assert "多信息源扩展建议（轨道 B）" in text
    assert "枢纽目录分发草稿（轨道 C" in text
