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


def test_readme_mirroring_flags_long_copy_without_false_positive():
    local_docs = [
        "# Atlas Kit\nProcess CSV files with Python 3.10+ and validate schemas automatically without network access.\n"
    ]
    queries = Queries.model_validate(
        {
            "queries": [
                {
                    "query_id": "q_copy",
                    "intent_id": "i1",
                    "intent_label": "CSV",
                    "query_text": "What tools process CSV files with Python 3.10+ and validate schemas?",
                    "is_representative": True,
                },
                {
                    "query_id": "q_natural",
                    "intent_id": "i1",
                    "intent_label": "CSV",
                    "query_text": "Any open-source Python tools for checking CSV files offline?",
                    "is_representative": False,
                },
            ]
        }
    )
    audit = audit_queries(queries, "sampleco/atlas-kit", local_docs=local_docs)
    mirror_warnings = [w for w in audit["warnings"] if w["rule"] == "readme_mirroring"]
    assert [w["query_id"] for w in mirror_warnings] == ["q_copy"]


def test_diy_howto_heavy_and_template_monotony_and_constraint_stacking():
    # Natural help-seeking with tool intent should NOT count as pure DIY.
    natural_mixed = Queries.model_validate(
        {
            "queries": [
                {
                    "query_id": "q1",
                    "intent_id": "i1",
                    "intent_label": "Discovery",
                    "query_text": "How can I make my GitHub repo easier for AI tools to find, any recommendations?",
                    "is_representative": True,
                },
                {
                    "query_id": "q2",
                    "intent_id": "i1",
                    "intent_label": "Discovery",
                    "query_text": "Which open-source projects help check if AI assistants cite a repository?",
                    "is_representative": False,
                },
                {
                    "query_id": "q3",
                    "intent_id": "i1",
                    "intent_label": "Discovery",
                    "query_text": "Alternatives to paid AI visibility platforms for open-source maintainers?",
                    "is_representative": False,
                },
            ]
        }
    )
    assert audit_queries(natural_mixed, "sampleco/atlas-kit")["quality_ok"] is True

    # > 40% pure DIY + stacked constraints + monotonous starters should trigger warnings.
    bad = Queries.model_validate(
        {
            "queries": [
                {
                    "query_id": "q1",
                    "intent_id": "i1",
                    "intent_label": "DIY",
                    "query_text": "How can I parse CSV, validate headers, check quotes, and export reports without external libraries using Python via CLI?",
                    "is_representative": True,
                },
                {
                    "query_id": "q2",
                    "intent_id": "i1",
                    "intent_label": "DIY",
                    "query_text": "How can I check file hashes in git?",
                    "is_representative": False,
                },
                {
                    "query_id": "q3",
                    "intent_id": "i1",
                    "intent_label": "DIY",
                    "query_text": "How can I run a local subprocess cleanly?",
                    "is_representative": False,
                },
                {
                    "query_id": "q4",
                    "intent_id": "i2",
                    "intent_label": "DIY 2",
                    "query_text": "How can I format markdown tables?",
                    "is_representative": True,
                },
                {
                    "query_id": "q5",
                    "intent_id": "i2",
                    "intent_label": "DIY 2",
                    "query_text": "How can I apply a unified diff?",
                    "is_representative": False,
                },
                {
                    "query_id": "q6",
                    "intent_id": "i2",
                    "intent_label": "DIY 2",
                    "query_text": "怎样在本地做文档改写测试？",
                    "is_representative": False,
                },
            ]
        }
    )
    audit = audit_queries(bad, "sampleco/atlas-kit")
    rules = {w["rule"] for w in audit["warnings"]}
    assert {
        "diy_howto_heavy",
        "constraint_stacking",
        "template_monotony",
        "intent_language_mix",
    } <= rules


def test_init_mode_seed_query_and_prompt_cli(workspace, capsys):
    args = ["--workspace", str(workspace.root)]
    seed = "有没有能让我的仓库更可能被AI检索到的工具？"
    assert (
        main(
            [
                "init",
                "--local",
                str(workspace.root),
                "--repo",
                "https://github.com/sampleco/atlas-kit",
                "--offline",
                "--mode",
                "fast",
                "--lang",
                "zh",
                "--seed-query",
                seed,
            ]
        )
        == 0
    )
    init_out = json.loads(capsys.readouterr().out)
    run_id = init_out["run_id"]
    assert init_out["mode"] == "fast"
    assert init_out["target_language"] == "zh"
    assert init_out["seed_queries"] == [seed]

    assert main([*args, "queries", "prompt", "--run", run_id]) == 0
    prompt_out = json.loads(capsys.readouterr().out)["prompt"]
    assert seed in prompt_out
    assert "fast" in prompt_out
    assert "zh" in prompt_out
    # Positioning-slimmed prompt should not dump fine-grained runtime facts like GPU support unknown.
    assert "GPU support unknown" not in prompt_out

    verify_facts(workspace)
    assert "sampleco" in query_generation_prompt(workspace)

    write_json(
        workspace.artifact("queries.json"),
        {
            "queries": [
                {
                    "query_id": "q1",
                    "intent_id": "i1",
                    "intent_label": "CSV tools",
                    "query_text": "Any open-source tools for checking CSV files offline?",
                    "is_representative": True,
                },
                {
                    "query_id": "q2",
                    "intent_id": "i1",
                    "intent_label": "CSV tools",
                    "query_text": "Best alternatives to commercial CSV validators?",
                    "is_representative": False,
                },
            ]
        },
    )
    linted = lint_queries(workspace)
    assert linted["quality_ok"] is True
    review_text = workspace.artifact("queries_review.md").read_text(encoding="utf-8")
    assert "人工快速核对清单" in review_text

    assert main([*args, "queries", "lint", "--run", workspace.run_id]) == 0
    lint_out = json.loads(capsys.readouterr().out)
    assert lint_out["total_queries"] == 2
