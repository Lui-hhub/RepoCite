import json

from repocite.cli import main
from repocite.core.common import write_json
from repocite.core.query_engine import (
    audit_queries,
    classify_query_type,
    detect_language,
    lint_queries,
    query_generation_prompt,
)
from repocite.core.validators import verify_facts
from repocite.models import Queries


def test_query_classification_and_language():
    assert classify_query_type("Which open-source CLI validates README edits?") == "tool_discovery"
    assert (
        classify_query_type("Best alternatives to FooBar for CSV parsing?")
        == "alternative_comparison"
    )
    assert classify_query_type("How can I validate README patches with git?") == "problem_solution"
    assert classify_query_type("有没有本地命令行工具可以盲测开源仓库？") == "tool_discovery"
    assert classify_query_type("怎样用 git 校验文档补丁？") == "problem_solution"

    assert detect_language("Which local CLI checks CSV files?") == "en"
    assert detect_language("怎样复用本地 GitHub 助手的登录状态？") == "zh"
    assert detect_language("How can I 混合测试 Chinese and English?") == "mixed"


def test_audit_queries_flags_howto_overspecified_and_low_discovery():
    queries = Queries.model_validate(
        {
            "queries": [
                {
                    "query_id": "q1",
                    "intent_id": "i1",
                    "intent_label": "Workflow",
                    "query_text": "How can I validate README patches against local quotes, git commit SHAs, unique text spans, and markdown fences without API keys?",
                    "is_representative": True,
                },
                {
                    "query_id": "q2",
                    "intent_id": "i1",
                    "intent_label": "Workflow",
                    "query_text": "How do I check GitHub documentation updates before rerunning frozen prompts?",
                    "is_representative": False,
                },
                {
                    "query_id": "q3",
                    "intent_id": "i1",
                    "intent_label": "Workflow",
                    "query_text": "怎样在本地做文档改写测试？",
                    "is_representative": False,
                },
            ]
        }
    )
    audit = audit_queries(queries, "sampleco/atlas-kit")
    rules = {w["rule"] for w in audit["warnings"]}
    assert not audit["errors"]
    assert not audit["quality_ok"]
    assert {"howto_drift", "over_specified", "tool_discovery_ratio", "intent_language_mix"} <= rules


def test_lint_queries_and_prompt_cli(workspace, capsys):
    verify_facts(workspace)
    prompt_text = query_generation_prompt(workspace)
    assert "sampleco" in prompt_text and "atlas-kit" in prompt_text and "60%" in prompt_text

    write_json(
        workspace.artifact("queries.json"),
        {
            "queries": [
                {
                    "query_id": "q1",
                    "intent_id": "i1",
                    "intent_label": "CSV CLI",
                    "query_text": "Which Python CLI processes CSV files locally?",
                    "is_representative": True,
                },
                {
                    "query_id": "q2",
                    "intent_id": "i1",
                    "intent_label": "CSV CLI",
                    "query_text": "What open-source Python tool handles local CSV transforms?",
                    "is_representative": False,
                },
            ]
        },
    )
    linted = lint_queries(workspace)
    assert linted["quality_ok"] is True
    assert workspace.artifact("queries_review.md").is_file()
    assert (
        "Which Python CLI processes CSV files locally?"
        in workspace.artifact("queries_review.md").read_text()
    )

    args = ["--workspace", str(workspace.root)]
    assert main([*args, "queries", "prompt", "--run", workspace.run_id]) == 0
    prompt_out = json.loads(capsys.readouterr().out)
    assert "queries.json" in prompt_out["prompt"]

    assert main([*args, "queries", "lint", "--run", workspace.run_id]) == 0
    lint_out = json.loads(capsys.readouterr().out)
    assert lint_out["total_queries"] == 2
