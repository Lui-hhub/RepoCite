import json
import sqlite3
import subprocess

import pytest

from repocite.core.common import RepoCiteError, read_json, write_json
from repocite.core.validators import (
    freeze_queries,
    prepare_queries,
    query_leaks,
    verified_facts,
    verify_facts,
    verify_proposal,
)


def save_proposal(ws, document):
    path = ws.artifact("draft.json")
    write_json(path, document)
    return path


def test_quote_whitespace_and_unknown(workspace):
    data = read_json(workspace.artifact("facts.json"))
    data["facts"][0]["quote"] = "Process   CSV\nfiles with Python 3.10+."
    write_json(workspace.artifact("facts.json"), data)
    assert verify_facts(workspace) == {"verified": 1, "unknown": 1}


def test_fake_quote(workspace):
    data = read_json(workspace.artifact("facts.json"))
    data["facts"][0]["quote"] = "GPU acceleration"
    write_json(workspace.artifact("facts.json"), data)
    with pytest.raises(RepoCiteError, match="quote not found"):
        verify_facts(workspace)


def test_fact_tamper(frozen):
    data = read_json(frozen.artifact("facts.json"))
    data["facts"][0]["statement"] = "New claim"
    write_json(frozen.artifact("facts.json"), data)
    with pytest.raises(RepoCiteError, match="changed after"):
        verified_facts(frozen)
    with pytest.raises(RepoCiteError, match="locked"):
        verify_facts(frozen)


def test_fact_escape(workspace, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("Evidence")
    (workspace.root / "escape.md").symlink_to(outside)
    write_json(
        workspace.artifact("facts.json"),
        {
            "facts": [
                {"fact_id": "f", "statement": "x", "file": "escape.md", "quote": "Evidence"},
            ]
        },
    )
    with pytest.raises(RepoCiteError, match="symlink"):
        verify_facts(workspace)


@pytest.mark.parametrize(
    "text",
    [
        "How do I use Atlas-Kit?",
        "atlas kit CSV tooling",
        "SAMPLECO libraries",
        "ＡＴＬＡＳ－ＫＩＴ",
        "Visit https://example.com",
        "Use www.example.dev",
        "Compare forbidden-brand",
    ],
)
def test_leaks(text):
    assert query_leaks(text, "sampleco/atlas-kit", ["forbidden brand"])


def test_short_brand_boundary():
    assert not query_leaks("programming tools", "go/abc")
    assert query_leaks("Go library", "go/abc")


def test_short_non_ascii_forbidden_brand():
    assert query_leaks("有什么百度搜索工具？", "sampleco/atlas-kit", ["百度"])


def test_freeze_immutable(frozen):
    with frozen.connection() as conn:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("UPDATE queries SET query_text='oops' WHERE run_id=?", (frozen.run_id,))
    queries, _ = prepare_queries(frozen)
    with pytest.raises(RepoCiteError, match="already frozen"):
        freeze_queries(frozen, queries)


def test_dedupe(workspace):
    verify_facts(workspace)
    q = {
        "query_id": "q1",
        "intent_id": "i",
        "intent_label": "Intent",
        "query_text": "What CSV tools exist?",
        "is_representative": True,
    }
    write_json(
        workspace.artifact("queries.json"),
        {"queries": [q, {**q, "query_id": "q2", "is_representative": False}]},
    )
    queries, removed = prepare_queries(workspace)
    assert removed == 1 and len(queries.queries) == 1


def test_valid_patch_git_apply(frozen, proposal):
    original = (frozen.root / "README.md").read_bytes()
    result = verify_proposal(frozen, save_proposal(frozen, proposal))
    assert (frozen.root / "README.md").read_bytes() == original
    subprocess.run(["git", "apply", "--check", result["diff"]], cwd=frozen.root, check=True)
    subprocess.run(["git", "apply", result["diff"]], cwd=frozen.root, check=True)
    assert proposal["doc_edits"][0]["new_text"] in (frozen.root / "README.md").read_text()


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("old_text", "not found", "exactly once"),
        ("old_text", "\n", "exactly once"),
        ("file", "tool.py", "allowlist"),
        ("fact_ids", ["f_unknown"], "known facts"),
        ("fact_ids", ["made_up"], "known facts"),
        ("query_ids", ["missing"], "Unknown intent"),
        ("query_ids", ["q3"], "do not belong"),
        ("new_text", "A broken [guide](missing.md)", "broken relative link"),
        ("new_text", "```python\nprint('oops')", "unclosed"),
    ],
)
def test_patch_rejections(frozen, proposal, field, value, message):
    proposal["doc_edits"][0][field] = value
    with pytest.raises(RepoCiteError, match=message):
        verify_proposal(frozen, save_proposal(frozen, proposal))


def test_stale_head(frozen, proposal):
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "advance"],
        cwd=frozen.root,
        check=True,
        capture_output=True,
    )
    with pytest.raises(RepoCiteError, match="base_commit"):
        verify_proposal(frozen, save_proposal(frozen, proposal))


def test_dirty_files(frozen, proposal):
    with (frozen.root / "README.md").open("a") as out:
        out.write("User edit\n")
    with pytest.raises(RepoCiteError, match="changed since init"):
        verify_proposal(frozen, save_proposal(frozen, proposal))


def test_snapshot_tamper(workspace):
    snapshot = read_json(workspace.artifact("repo_snapshot.json"))
    snapshot["forbidden_terms"] = ["tampered"]
    write_json(workspace.artifact("repo_snapshot.json"), snapshot)
    with pytest.raises(RepoCiteError, match="initialization audit"):
        verify_facts(workspace)


@pytest.mark.parametrize(
    ("old", "new"), [("old", "new"), ("a\nold", "a\nnew\n"), ("a\r\nold\r\n", "a\r\nnew\r\n")]
)
def test_diff_line_endings(tmp_path, old, new):
    from repocite.core.validators import make_diff

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_bytes(old.encode())
    result = subprocess.run(
        ["git", "apply", "-"],
        input=make_diff("README.md", old, new),
        cwd=tmp_path,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0
    assert (tmp_path / "README.md").read_bytes() == new.encode()


def test_overlapping_blocks(frozen, proposal):
    proposal["doc_edits"].append(
        {**proposal["doc_edits"][0], "old_text": "CSV files", "new_text": "CSV input"}
    )
    with pytest.raises(RepoCiteError, match="overlap"):
        verify_proposal(frozen, save_proposal(frozen, proposal))


def test_no_actionable(frozen):
    result = verify_proposal(
        frozen,
        save_proposal(
            frozen,
            {
                "change_id": "no_change",
                "base_commit": frozen.run["base_commit"],
                "status": "no_actionable_gap",
                "hypothesis": "No supported expression gap found.",
            },
        ),
    )
    assert result["diff"] is None
    with frozen.connection() as conn:
        assert (
            json.loads(
                conn.execute(
                    "SELECT detail_json FROM audit_events ORDER BY event_id DESC LIMIT 1"
                ).fetchone()[0]
            )["status"]
            == "no_actionable_gap"
        )


def test_proposal_create_doc_and_cross_link_git_apply(frozen, proposal):
    proposal["doc_edits"][0]["new_text"] = (
        "Process CSV files locally using Python 3.10+.\n\nSee [中文说明](README.zh-CN.md#快速开始).\n"
    )
    proposal["doc_edits"].append(
        {
            "action": "create",
            "file": "README.zh-CN.md",
            "old_text": "",
            "new_text": "# Atlas Kit\n\n## 快速开始\n\n使用 Python 3.10+ 处理 CSV，返回 [English](README.md)。\n",
            "intent_ids": ["i1"],
            "query_ids": ["q1"],
            "fact_ids": ["f1"],
            "reference_repos": [],
            "reason": "Split Chinese documentation into a dedicated README.zh-CN.md",
        }
    )
    verified = verify_proposal(frozen, save_proposal(frozen, proposal))
    subprocess.run(["git", "apply", "--check", verified["diff"]], cwd=frozen.root, check=True)
    subprocess.run(["git", "apply", verified["diff"]], cwd=frozen.root, check=True)
    assert (frozen.root / "README.zh-CN.md").is_file()
    assert "README.zh-CN.md#快速开始" in (frozen.root / "README.md").read_text(encoding="utf-8")
    assert "快速开始" in (frozen.root / "README.zh-CN.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("file_name", "new_text", "message"),
    [
        ("README.md", "# Duplicate", "already exists"),
        ("malicious.py", "print(1)\n", "documentation files"),
        (".github/workflows/ci.yml", "name: ci\n", "not allowed"),
        ("../escape.md", "# Escape\n", "not allowed"),
        ("README.zh-CN.md", "Broken [link](missing.md)\n", "broken relative link"),
    ],
)
def test_proposal_create_rejections(frozen, proposal, file_name, new_text, message):
    proposal["doc_edits"] = [
        {
            "action": "create",
            "file": file_name,
            "old_text": "",
            "new_text": new_text,
            "intent_ids": ["i1"],
            "query_ids": ["q1"],
            "fact_ids": ["f1"],
            "reference_repos": [],
            "reason": "Attempt create",
        }
    ]
    with pytest.raises(RepoCiteError, match=message):
        verify_proposal(frozen, save_proposal(frozen, proposal))
