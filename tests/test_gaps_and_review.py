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
