import csv
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from repocite.core.common import RepoCiteError, read_json, write_json
from repocite.core.measure import create_batch, export_manual, import_results
from repocite.core.probe import evaluate, phrases, source_updated, verified_proposal
from repocite.core.reporter import gaps, report
from repocite.core.validators import freeze_queries, prepare_queries, verify_facts, verify_proposal
from repocite.models import RunnerConfig

HOME = "https://github.com/sampleco/atlas-kit"


def fill(ws, batch, tmp_path, *, hit=True, searched=True):
    pack = tmp_path / "pack.json"
    export_manual(ws, batch["batch_id"], pack)
    answer = (
        f"Use [Atlas-Kit]({HOME})."
        if hit
        else "Use a [different tool](https://github.com/other/csv)."
    )
    payload = {
        "batch_id": batch["batch_id"],
        "results": [
            {
                "call_id": task["call_id"],
                "query_text": task["query_text"],
                "result": {
                    "answer": answer,
                    "searched": searched,
                    "sources": [HOME if hit else "https://github.com/other/csv"],
                },
                "raw_output": answer,
            }
            for task in read_json(pack)["tasks"]
        ],
    }
    result_path = tmp_path / "results.json"
    write_json(result_path, payload)
    return import_results(ws, batch["batch_id"], result_path)


def publish_locally(ws, proposal):
    path = ws.artifact("draft.json")
    write_json(path, proposal)
    verified = verify_proposal(ws, path)
    subprocess.run(["git", "apply", verified["diff"]], cwd=ws.root, check=True)
    subprocess.run(["git", "add", "README.md"], cwd=ws.root, check=True)
    subprocess.run(["git", "commit", "-m", "wording"], cwd=ws.root, check=True, capture_output=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ws.root, text=True).strip()
    record, parsed, receipt = verified_proposal(ws)
    return sha, record, parsed, receipt


def test_source_update_checks_commit_default_and_exact_content(frozen, proposal):
    sha, _, parsed, receipt = publish_locally(frozen, proposal)
    content = (frozen.root / "README.md").read_bytes()

    def transport(request):
        if "/compare/" in str(request.url):
            return httpx.Response(200, json={"status": "identical"})
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(200, content=content)
        return httpx.Response(200, json={"default_branch": "main", "sha": sha})

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        assert (
            source_updated(frozen, parsed, receipt, sha, client=client)["source_updated"] == "true"
        )

    def stale(request):
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(200, text="old version")
        return transport(request)

    with httpx.Client(transport=httpx.MockTransport(stale)) as client:
        assert (
            source_updated(frozen, parsed, receipt, sha, client=client)["source_updated"] == "false"
        )

    def side_branch(request):
        if "/compare/" in str(request.url):
            return httpx.Response(200, json={"status": "diverged"})
        return transport(request)

    with httpx.Client(transport=httpx.MockTransport(side_branch)) as client:
        assert (
            source_updated(frozen, parsed, receipt, sha, client=client)["reason"]
            == "commit_not_on_default_branch"
        )


def test_source_network_unknown_and_wrong_commit(frozen, proposal):
    sha, _, parsed, receipt = publish_locally(frozen, proposal)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503))) as client:
        assert (
            source_updated(frozen, parsed, receipt, sha, client=client)["source_updated"]
            == "unknown"
        )
    with pytest.raises(RepoCiteError, match="verified replacement"):
        source_updated(frozen, parsed, receipt, frozen.run["base_commit"])


def test_source_gate_cannot_be_forced(frozen, proposal, tmp_path, monkeypatch):
    config = RunnerConfig(kind="manual")
    baseline = create_batch(frozen, "manual", config)
    fill(frozen, baseline, tmp_path)
    sha, _, _, _ = publish_locally(frozen, proposal)
    monkeypatch.setattr(
        "repocite.core.probe.source_updated",
        lambda *args: {"source_updated": "false", "commit": sha},
    )
    with pytest.raises(RepoCiteError, match="evaluation stopped"):
        evaluate(frozen, "manual", config, commit=sha, force_eval=True)
    with frozen.connection() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM eval_batches WHERE phase='post_eval'").fetchone()[0]
            == 0
        )


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (False, True, "improved"),
        (True, False, "regressed"),
        (True, True, "mixed"),
    ],
)
def test_complete_reports(frozen, tmp_path, before, after, expected):
    config = RunnerConfig(kind="manual")
    baseline = create_batch(frozen, "manual", config)
    fill(frozen, baseline, tmp_path, hit=before)
    post = create_batch(frozen, "manual", config, "post_eval")
    fill(frozen, post, tmp_path, hit=after)
    result = report(frozen)
    assert result["verdict"] == expected
    assert result["repository"]["repo_id"] == "sampleco/atlas-kit"
    assert result["repository"]["base_commit"] == frozen.run["base_commit"]
    assert result["runners"]["manual"]["baseline"]["planned"] == 5
    assert result["runners"]["manual"]["intents"]["i1"]["label"] == "CSV processing"
    assert Path(result["html"]).is_file() and Path(result["csv"]).is_file()
    assert "q1" in Path(result["csv"]).read_text(encoding="utf-8-sig")
    assert "sampleco/atlas-kit" in Path(result["html"]).read_text()
    assert "按意图对照" in Path(result["html"]).read_text()


def test_partial_unknown_and_no_post_are_insufficient(frozen, tmp_path):
    config = RunnerConfig(kind="manual")
    baseline = create_batch(frozen, "manual", config)
    fill(frozen, baseline, tmp_path, hit=False, searched=None)
    assert report(frozen)["verdict"] == "insufficient_evidence"
    post = create_batch(frozen, "manual", config, "post_eval", intents=["i1"])
    fill(frozen, post, tmp_path, hit=True)
    result = report(frozen)
    assert not result["runners"]["manual"]["comparable"]
    assert result["verdict"] == "insufficient_evidence"


def test_gaps_real_visible_candidates_and_protection(frozen, tmp_path):
    baseline = create_batch(frozen, "manual", RunnerConfig(kind="manual"))
    fill(frozen, baseline, tmp_path, hit=False)
    result = gaps(frozen)
    assert all(g["priority"] == 1 for g in result["gaps"])
    assert (
        result["gaps"][0]["reference_candidates"][0]["repo_url"] == "https://github.com/other/csv"
    )
    other = create_batch(frozen, "second", RunnerConfig(kind="manual"))
    fill(frozen, other, tmp_path, hit=True)
    assert len(gaps(frozen, "second")["protected_queries"]) == 3


def test_probe_is_soft_and_manual_resumable(frozen, proposal, tmp_path, monkeypatch):
    from repocite.core.probe import version_evidence

    config = RunnerConfig(kind="manual")
    baseline = create_batch(frozen, "manual", config)
    fill(frozen, baseline, tmp_path, hit=False)
    sha, _, parsed, _ = publish_locally(frozen, proposal)
    monkeypatch.setattr(
        "repocite.core.probe.source_updated",
        lambda *args: {"source_updated": "true", "commit": sha},
    )
    exported = evaluate(frozen, "manual", config, commit=sha, export=tmp_path / "probe.json")
    probe = {"batch_id": exported["batch_id"]}
    fill(frozen, probe, tmp_path, hit=True)  # No new or old phrase is visible in this response.
    added, removed = phrases(parsed)
    assert version_evidence(frozen, probe["batch_id"], added, removed) == "unknown"
    deferred = evaluate(frozen, "manual", config, commit=sha, probe_batch=probe["batch_id"])
    assert deferred["status"] == "pending_observation"
    exported_post = evaluate(
        frozen, "manual", config, commit=sha, probe_batch=probe["batch_id"], force_eval=True
    )
    fill(frozen, {"batch_id": exported_post["batch_id"]}, tmp_path, hit=True)
    assert report(frozen)["verdict"] == "improved"


def test_html_escapes_untrusted_output(workspace, tmp_path):
    # Even a valid frozen query is untrusted display data.
    frozen = workspace
    verify_facts(frozen)
    write_json(
        frozen.artifact("queries.json"),
        {
            "queries": [
                {
                    "query_id": "q_html",
                    "intent_id": "i_html",
                    "intent_label": "CSV",
                    "query_text": "<script>alert(1)</script> Which tools process CSV files?",
                    "is_representative": True,
                }
            ]
        },
    )
    queries, _ = prepare_queries(frozen)
    freeze_queries(frozen, queries)
    config = RunnerConfig(kind="manual")
    batch = create_batch(frozen, "manual", config)
    fill(frozen, batch, tmp_path)
    generated = report(frozen)
    page = Path(generated["html"]).read_text()
    assert "<script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


@pytest.mark.parametrize(
    ("wording", "searched", "expected"),
    [
        ("A meaningful new phrase", True, "new_observed"),
        ("A meaningful old phrase", True, "old_observed"),
        ("No recognizable version", True, "unknown"),
        ("A meaningful new phrase", None, "unknown"),
    ],
)
def test_soft_version_states(frozen, tmp_path, wording, searched, expected):
    from repocite.core.probe import version_evidence

    batch = create_batch(
        frozen, "manual", RunnerConfig(kind="manual"), "probe", 0, probe_queries=["Version probe"]
    )
    pack = tmp_path / "probe_pack.json"
    export_manual(frozen, batch["batch_id"], pack)
    task = read_json(pack)["tasks"][0]
    answer = f'Visible source wording: "{wording}". [Source]({HOME})'
    path = tmp_path / "probe_result.json"
    write_json(
        path,
        {
            "batch_id": batch["batch_id"],
            "results": [
                {
                    "call_id": task["call_id"],
                    "query_text": task["query_text"],
                    "result": {"answer": answer, "searched": searched, "sources": [HOME]},
                    "raw_output": answer,
                }
            ],
        },
    )
    import_results(frozen, batch["batch_id"], path)
    assert (
        version_evidence(
            frozen, batch["batch_id"], ["A meaningful new phrase"], ["A meaningful old phrase"]
        )
        == expected
    )


@pytest.mark.parametrize("consumer", ["report", "gaps", "probe"])
def test_changed_raw_evidence_is_rejected(frozen, tmp_path, consumer):
    from repocite.core.probe import version_evidence

    batch = create_batch(frozen, "manual", RunnerConfig(kind="manual"))
    fill(frozen, batch, tmp_path)
    with frozen.connection() as conn:
        row = conn.execute(
            "SELECT * FROM observations WHERE batch_id=? LIMIT 1", (batch["batch_id"],)
        ).fetchone()
    path = Path(row["raw_output_path"])
    raw = read_json(path)
    raw["stdout"] += "\nUnapproved modification"
    write_json(path, raw)
    with pytest.raises(RepoCiteError, match="audit receipt"):
        if consumer == "report":
            report(frozen)
        elif consumer == "gaps":
            gaps(frozen)
        else:
            version_evidence(frozen, batch["batch_id"], ["new"], ["old"])


def test_recheck_csv_is_separate_from_post_evaluation(frozen, tmp_path):
    config = RunnerConfig(kind="manual")
    for phase in ("baseline", "post_eval"):
        batch = create_batch(frozen, "manual", config, phase)
        fill(frozen, batch, tmp_path, hit=False)
    recheck = create_batch(frozen, "manual", config, "recheck", intents=["i1"])
    fill(frozen, recheck, tmp_path, hit=True)
    result = report(frozen)
    assert result["verdict"] == "mixed"  # A later partial recheck does not replace the full post.
    assert result["runners"]["manual"]["post_eval"]["target_cited"]["hits"] == 0
    with Path(result["csv"]).open(encoding="utf-8-sig", newline="") as source:
        rows = list(csv.DictReader(source))
    rechecked = [row for row in rows if row["comparison_phase"] == "recheck"]
    assert len(rows) == 8 and len(rechecked) == 3
    assert all(
        row["recheck_target_cited"] == "1" and not row["post_eval_target_cited"]
        for row in rechecked
    )


def test_unpublished_metadata_does_not_enter_probe(frozen, proposal, tmp_path, monkeypatch):
    config = RunnerConfig(kind="manual")
    baseline = create_batch(frozen, "manual", config)
    fill(frozen, baseline, tmp_path)
    proposal["metadata_suggestions"] = [
        {
            "field": "description",
            "value": "A metadata wording that has not been published",
            "fact_ids": ["f1"],
            "reason": "Clarify supported CSV usage",
        }
    ]
    sha, _, _, _ = publish_locally(frozen, proposal)
    monkeypatch.setattr(
        "repocite.core.probe.source_updated",
        lambda *args: {"source_updated": "true", "commit": sha},
    )
    exported = evaluate(frozen, "manual", config, commit=sha, export=tmp_path / "version.json")
    pack = read_json(Path(exported["export"]))
    assert all("metadata wording" not in task["query_text"] for task in pack["tasks"])


def test_two_runners_keep_independent_directions_and_counts(frozen, tmp_path):
    config = RunnerConfig(kind="manual")
    for runner, before, after in (("runner_a", False, True), ("runner_b", True, False)):
        baseline = create_batch(frozen, runner, config)
        fill(frozen, baseline, tmp_path, hit=before)
        post = create_batch(frozen, runner, config, "post_eval")
        fill(frozen, post, tmp_path, hit=after)
    result = report(frozen)
    assert result["verdict"] == "mixed"
    assert result["runners"]["runner_a"]["verdict"] == "improved"
    assert result["runners"]["runner_b"]["verdict"] == "regressed"
    assert result["runners"]["runner_a"]["post_eval"]["target_cited"]["hits"] == 5
    assert result["runners"]["runner_b"]["post_eval"]["target_cited"]["hits"] == 0
    with Path(result["csv"]).open(encoding="utf-8-sig", newline="") as source:
        rows = list(csv.DictReader(source))
    assert len(rows) == 10
    assert {row["runner_name"] for row in rows} == {"runner_a", "runner_b"}


def test_index_check_and_extra_source_surface_hits_stay_separate_from_verdict(frozen, tmp_path):
    from repocite.core.probe import check_indexation

    # 1) Manual index-check probe export
    manual_cfg = RunnerConfig(kind="manual")
    exported = check_indexation(
        frozen,
        "manual",
        manual_cfg,
        extra_sources=["https://pypi.org/project/atlas-kit/"],
        export=tmp_path / "idx_pack.json",
    )
    assert len(read_json(Path(exported["export"]))["tasks"]) >= 2

    # 2) CLI index-check with dummy python script returning repo + PyPI URLs
    script = tmp_path / "fake_runner.py"
    script.write_text(
        "import json, sys\n"
        "q = sys.argv[1]\n"
        "url = 'https://pypi.org/project/atlas-kit/' if 'pypi.org' in q else 'https://github.com/sampleco/atlas-kit'\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'web_search','status':'completed','action':{'type':'search','queries':[q]},'sources':[{'url':url,'title':'Match'}]}}))\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Found ' + url}}))\n"
    )
    cli_cfg = RunnerConfig(
        kind="cli", command=[sys.executable, str(script), "{prompt}"], parser="codex_jsonl"
    )
    idx_res = check_indexation(
        frozen,
        "cli_probe",
        cli_cfg,
        extra_sources=["https://pypi.org/project/atlas-kit/"],
    )
    assert idx_res["repo_indexed"] is True
    assert idx_res["surfaces"][0]["status"] == "indexed_observed"
    assert idx_res["surfaces"][1]["status"] == "indexed_observed"

    # 3) Report keeps primary verdict 'mixed' (0/5 -> 0/5) even when PyPI extra source hits in post_eval
    baseline = create_batch(frozen, "manual", manual_cfg, "baseline")
    fill(frozen, baseline, tmp_path, hit=False)
    post = create_batch(frozen, "manual", manual_cfg, "post_eval")
    pack = tmp_path / "post_pack.json"
    export_manual(frozen, post["batch_id"], pack)
    tasks = read_json(pack)["tasks"]
    res_file = tmp_path / "post_results.json"
    write_json(
        res_file,
        {
            "batch_id": post["batch_id"],
            "results": [
                {
                    "call_id": t["call_id"],
                    "query_text": t["query_text"],
                    "result": {
                        "answer": "Use https://pypi.org/project/atlas-kit/ for CSV.",
                        "searched": True,
                        "sources": ["https://pypi.org/project/atlas-kit/"],
                    },
                    "raw_output": "Use https://pypi.org/project/atlas-kit/ for CSV.",
                }
                for t in tasks
            ],
        },
    )
    import_results(frozen, post["batch_id"], res_file)
    rep = report(frozen)
    assert rep["verdict"] == "mixed"  # Primary repo remained 0/5 -> 0/5!
    assert rep["runners"]["manual"]["post_eval"]["target_cited"]["hits"] == 0
    sh_post = rep["runners"]["manual"]["surface_hits"]["post_eval"]
    assert sh_post["in_sources"]["hits"] == 5 and sh_post["cited"]["hits"] == 5
    assert sh_post["by_source"][0]["kind"] == "pypi"
    assert rep["indexation"]["repo_indexed"] is True
    html_text = Path(rep["html"]).read_text(encoding="utf-8")
    assert "扩展信息源命中" in html_text
    assert "第 0 层 · 搜索索引状态" in html_text
