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


def test_non_doc_commit_allows_verify(frozen, proposal):
    subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "advance code"],
        cwd=frozen.root,
        check=True,
        capture_output=True,
    )
    verified = verify_proposal(frozen, save_proposal(frozen, proposal))
    assert verified["head_advanced"] is True


def test_doc_commit_rejects_verify(frozen, proposal):
    (frozen.root / "README.md").write_text("# Atlas-Kit\nChanged committed doc.\n")
    subprocess.run(
        ["git", "commit", "-am", "modify doc"],
        cwd=frozen.root,
        check=True,
        capture_output=True,
    )
    with pytest.raises(RepoCiteError, match="changed since init"):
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


def test_source_suggestions_and_distribution_drafts_validation(frozen, proposal):
    proposal["source_suggestions"] = [
        {
            "kind": "pypi",
            "name": "atlas-kit PyPI package",
            "target_url": "https://pypi.org/project/atlas-kit/",
            "fact_ids": ["f1"],
            "reason": "Increase high-authority indexable surfaces.",
            "checklist": ["Publish sdist/wheel to PyPI", "Verify project_urls link back to GitHub"],
        }
    ]
    proposal["distribution_drafts"] = [
        {
            "target_repo": "awesome-org/awesome-csv",
            "entry_text": "- [atlas-kit](https://github.com/sampleco/atlas-kit) - Local Python 3.10+ CSV processor.",
            "fact_ids": ["f1"],
            "reason": "Hub repo appeared at rank #1 in baseline search results.",
        }
    ]
    verified = verify_proposal(frozen, save_proposal(frozen, proposal))
    assert len(verified["source_suggestions"]) == 1
    assert len(verified["distribution_drafts"]) == 1

    bad = dict(proposal)
    bad["change_id"] = "change2"
    bad["source_suggestions"] = [{**proposal["source_suggestions"][0], "fact_ids": ["f_unknown"]}]
    with pytest.raises(RepoCiteError, match="known facts"):
        verify_proposal(frozen, save_proposal(frozen, bad))


def test_cross_run_change_id_reuse_and_legacy_db_migration(frozen, proposal, tmp_path):
    from repocite.core.workspace import initialize

    verify_proposal(frozen, save_proposal(frozen, proposal))
    # A second run in the same repo can reuse change_id="change1".
    ws2 = initialize(
        frozen.root, "https://github.com/sampleco/atlas-kit", ["README.md"], offline=True
    )
    write_json(ws2.artifact("facts.json"), read_json(frozen.artifact("facts.json")))
    verify_facts(ws2)
    write_json(ws2.artifact("queries.json"), read_json(frozen.artifact("queries.json")))
    queries2, _ = prepare_queries(ws2)
    freeze_queries(ws2, queries2)
    prop2 = {**proposal, "base_commit": ws2.run["base_commit"]}
    verified2 = verify_proposal(ws2, save_proposal(ws2, prop2))
    assert verified2["change_id"] == "change1"

    # Legacy single-PK proposals table migrates cleanly to composite (run_id, change_id) PK.
    from repocite import db

    legacy_db = tmp_path / "legacy.db"
    with sqlite3.connect(legacy_db) as raw_conn:
        raw_conn.executescript(
            """
            CREATE TABLE runs (run_id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, repo_url TEXT NOT NULL,
             local_path TEXT NOT NULL, docs_url TEXT, allowed_files_json TEXT NOT NULL,
             base_commit TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE proposals (
             change_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id), base_commit TEXT NOT NULL,
             published_commit TEXT, proposal_json_path TEXT NOT NULL, diff_path TEXT, metadata_updated INTEGER,
             source_updated TEXT, search_version_evidence TEXT, eval_batch_id TEXT, verdict TEXT,
             created_at TEXT NOT NULL, published_at TEXT, evaluated_at TEXT);
            INSERT INTO runs VALUES ('r1','a/b','https://github.com/a/b','/tmp','https://x','["README.md"]','abc','initialized','t','t');
            INSERT INTO runs VALUES ('r2','a/b','https://github.com/a/b','/tmp','https://x','["README.md"]','abc','initialized','t','t');
            INSERT INTO proposals (change_id, run_id, base_commit, proposal_json_path, created_at)
             VALUES ('c1','r1','abc','/tmp/c1.json','t');
            """
        )
    with db.connect(legacy_db) as conn:
        cols = conn.execute("PRAGMA table_info(proposals)").fetchall()
        pk_map = {row[1]: row[5] for row in cols}
        assert pk_map["run_id"] > 0 and pk_map["change_id"] > 0
        db.insert(
            conn,
            "proposals",
            {
                "run_id": "r2",
                "change_id": "c1",
                "base_commit": "abc",
                "proposal_json_path": "/tmp/c1_r2.json",
                "created_at": "t",
            },
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM proposals WHERE change_id='c1'").fetchone()[0] == 2
        )
