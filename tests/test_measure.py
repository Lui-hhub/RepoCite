import json
import sqlite3
import sys
from pathlib import Path

import pytest

from repocite.core.common import RepoCiteError, read_json, write_json
from repocite.core.measure import (
    create_batch,
    ensure_comparable,
    execute_batch,
    export_manual,
    import_results,
)
from repocite.models import RunnerConfig


def cli_config(tmp_path, *, fail_q2=False):
    script = tmp_path / "runner.py"
    calls = tmp_path / "calls.jsonl"
    script.write_text(
        "import sys,json,os\n"
        f"with open({str(calls)!r},'a') as out: out.write(json.dumps({{'query':sys.argv[1],'pid':os.getpid(),'cwd':os.getcwd()}})+'\\n')\n"
        + ("if 'How can' in sys.argv[1]: sys.exit(1)\n" if fail_q2 else "")
        + "print(json.dumps({'answer':'Use [Atlas-Kit](https://github.com/sampleco/atlas-kit).','searched':True,'sources':['https://github.com/sampleco/atlas-kit']}))\n"
    )
    return (
        RunnerConfig(
            command=[sys.executable, str(script), "{query}"], parser="strict_json", concurrency=2
        ),
        calls,
        script,
    )


def test_calls_repeats_resume_and_immutability(frozen, tmp_path):
    config, calls, _ = cli_config(tmp_path)
    batch = create_batch(frozen, "fixture", config)
    assert batch["total_planned"] == 5
    result = execute_batch(frozen, batch["batch_id"])
    assert result["total_completed"] == 5
    entries = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(entries) == len({e["pid"] for e in entries}) == 5
    assert all(str(frozen.root) not in e["cwd"] for e in entries)
    execute_batch(frozen, batch["batch_id"])
    assert len(calls.read_text().splitlines()) == 5
    with frozen.connection() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM observations WHERE target_cited=1").fetchone()[0]
            == 5
        )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(
                "UPDATE observations SET searched=0 WHERE batch_id=?", (batch["batch_id"],)
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_events")
    with pytest.raises(RepoCiteError, match="already exists"):
        create_batch(frozen, "fixture", config)


def test_resume_only_failed(frozen, tmp_path):
    config, calls, script = cli_config(tmp_path, fail_q2=True)
    batch = create_batch(frozen, "fixture", config)
    result = execute_batch(frozen, batch["batch_id"])
    assert result["total_failed"] == 1 and result["total_completed"] == 4
    script.write_text(
        script.read_text().replace(
            "if 'How can' in sys.argv[1]: sys.exit(1)", "# fixed test runner"
        )
    )
    result = execute_batch(frozen, batch["batch_id"])
    assert result["total_completed"] == 5 and result["total_failed"] == 0
    assert len(calls.read_text().splitlines()) == 6
    assert len(list(frozen.artifact("raw").glob("*.json"))) == 6


def test_recover_raw_before_db_commit(frozen, tmp_path, monkeypatch):
    import repocite.core.measure as module

    config, calls, _ = cli_config(tmp_path)
    config.concurrency = 1
    batch = create_batch(frozen, "fixture", config, repeats=0)
    original = module._persist

    def crash(*args, **kwargs):
        raise RuntimeError("crash after raw write")

    monkeypatch.setattr(module, "_persist", crash)
    with pytest.raises(RuntimeError):
        execute_batch(frozen, batch["batch_id"])
    # Thread pool may have already executed its scheduled calls, but only durable successful
    # raw records can be recovered. Check that the first durable record isn't executed again.
    persisted = read_json(next(frozen.artifact("raw").glob("obs_*.json")))
    query = persisted["query_text"]
    before = sum(json.loads(line)["query"] == query for line in calls.read_text().splitlines())
    monkeypatch.setattr(module, "_persist", original)
    execute_batch(frozen, batch["batch_id"])
    after = sum(json.loads(line)["query"] == query for line in calls.read_text().splitlines())
    assert after == before


def test_changed_config_not_comparable(frozen, tmp_path):
    assert RunnerConfig(command=["echo", "{query}"]).concurrency == 5
    config, _, _ = cli_config(tmp_path)
    batch = create_batch(frozen, "fixture", config)
    execute_batch(frozen, batch["batch_id"])
    # Changing scheduling knobs keeps baseline comparable.
    tuned = config.model_copy(update={"concurrency": 5, "timeout_seconds": 240})
    assert ensure_comparable(frozen, "fixture", tuned)["batch_id"] == batch["batch_id"]
    config.parser = "auto_markdown"
    with pytest.raises(RepoCiteError, match="differs"):
        ensure_comparable(frozen, "fixture", config)


def test_manual_pack_and_exact_import(frozen, tmp_path):
    config = RunnerConfig(kind="manual")
    batch = create_batch(frozen, "web", config, repeats=0)
    path = tmp_path / "blind_pack.json"
    export_manual(frozen, batch["batch_id"], path)
    pack = read_json(path)
    assert "atlas-kit" not in path.read_text() and "sampleco" not in path.read_text()
    assert str(frozen.root) not in path.read_text() and frozen.run_id not in path.read_text()
    assert len(list((tmp_path / "blind_pack_tasks").glob("*.json"))) == 3
    payload = {
        "batch_id": batch["batch_id"],
        "results": [
            {
                "call_id": task["call_id"],
                "query_text": task["query_text"],
                "result": {"answer": "No results.", "sources": [], "searched": None},
                "raw_output": "No results.",
            }
            for task in pack["tasks"]
        ],
    }
    results_path = tmp_path / "results.json"
    write_json(results_path, payload)
    assert import_results(frozen, batch["batch_id"], results_path)["total_completed"] == 3
    with pytest.raises(RepoCiteError, match="overwrite"):
        import_results(frozen, batch["batch_id"], results_path)


def test_manual_wrong_query_rejected(frozen, tmp_path):
    batch = create_batch(frozen, "manual", RunnerConfig(kind="manual"), repeats=0)
    with frozen.connection() as conn:
        row = conn.execute(
            "SELECT * FROM observations WHERE batch_id=? LIMIT 1", (batch["batch_id"],)
        ).fetchone()
    path = tmp_path / "wrong.json"
    write_json(
        path,
        {
            "batch_id": batch["batch_id"],
            "results": [
                {
                    "call_id": row["call_id"],
                    "query_text": "wrong query",
                    "result": {"answer": "x"},
                    "raw_output": "x",
                }
            ],
        },
    )
    with pytest.raises(RepoCiteError, match="does not match"):
        import_results(frozen, batch["batch_id"], path)


def test_command_identity_and_missing_query_rejected(frozen):
    with pytest.raises(RepoCiteError, match="target identity"):
        create_batch(frozen, "bad", RunnerConfig(command=["tool", "atlas-kit", "{query}"]))
    with pytest.raises(RepoCiteError, match="must pass"):
        create_batch(frozen, "bad", RunnerConfig(command=["tool"]))


def test_planned_query_cannot_change(frozen):
    batch = create_batch(frozen, "manual", RunnerConfig(kind="manual"))
    with frozen.connection() as conn:
        with pytest.raises(sqlite3.IntegrityError, match="plans are immutable"):
            conn.execute(
                "UPDATE observations SET query_text='different' WHERE batch_id=?",
                (batch["batch_id"],),
            )


def test_manual_invisible_sources_rejected(frozen, tmp_path):
    batch = create_batch(frozen, "manual", RunnerConfig(kind="manual"), repeats=0)
    with frozen.connection() as conn:
        obs = conn.execute(
            "SELECT * FROM observations WHERE batch_id=? LIMIT 1", (batch["batch_id"],)
        ).fetchone()
    path = tmp_path / "invisible.json"
    write_json(
        path,
        {
            "batch_id": batch["batch_id"],
            "results": [
                {
                    "call_id": obs["call_id"],
                    "query_text": obs["query_text"],
                    "result": {
                        "answer": "No links",
                        "sources": ["https://github.com/sampleco/atlas-kit"],
                    },
                    "raw_output": "No links",
                }
            ],
        },
    )
    with pytest.raises(RepoCiteError, match="must appear"):
        import_results(frozen, batch["batch_id"], path)


def test_manual_reexport_removes_completed_task_files(frozen, tmp_path):
    batch = create_batch(frozen, "manual", RunnerConfig(kind="manual"), repeats=0)
    pack = tmp_path / "blind.json"
    exported = export_manual(frozen, batch["batch_id"], pack)
    task = read_json(pack)["tasks"][0]
    results = tmp_path / "result.json"
    write_json(
        results,
        {
            "batch_id": batch["batch_id"],
            "results": [
                {
                    "call_id": task["call_id"],
                    "query_text": task["query_text"],
                    "result": {"answer": "No results"},
                    "raw_output": "No results",
                }
            ],
        },
    )
    import_results(frozen, batch["batch_id"], results)
    task_dir = Path(exported["task_directory"])
    unrelated = task_dir / "notes.txt"
    unrelated.write_text("User notes")
    export_manual(frozen, batch["batch_id"], pack)
    assert len(read_json(pack)["tasks"]) == 2
    assert len(list(task_dir.glob("*.json"))) == 2
    assert not (task_dir / f"{task['call_id']}.json").exists()
    assert unrelated.read_text() == "User notes"


def test_manual_reexport_preserves_user_edits(frozen, tmp_path):
    batch = create_batch(frozen, "manual", RunnerConfig(kind="manual"))
    pack = tmp_path / "blind.json"
    exported = export_manual(frozen, batch["batch_id"], pack)
    task_file = next(Path(exported["task_directory"]).glob("*.json"))
    task_file.write_text('{"user_note":"keep"}')
    with pytest.raises(RepoCiteError, match="was edited"):
        export_manual(frozen, batch["batch_id"], pack)
    assert task_file.read_text() == '{"user_note":"keep"}'


@pytest.mark.parametrize(("intents", "planned"), [(4, 16), (5, 20)])
def test_default_full_measurement_quota(workspace, intents, planned):
    from repocite.core.validators import freeze_queries, prepare_queries, verify_facts

    verify_facts(workspace)
    write_json(
        workspace.artifact("queries.json"),
        {
            "queries": [
                {
                    "query_id": f"q_{intent}_{variant}",
                    "intent_id": f"intent_{intent}",
                    "intent_label": f"Workflow {intent}",
                    "query_text": f"Which Python CSV tool supports workflow {intent}, scenario {variant}?",
                    "is_representative": variant == 0,
                }
                for intent in range(intents)
                for variant in range(3)
            ]
        },
    )
    queries, _ = prepare_queries(workspace)
    freeze_queries(workspace, queries)
    batch = create_batch(workspace, "manual", RunnerConfig(kind="manual"))
    assert batch["total_planned"] == planned
    with workspace.connection() as conn:
        counts = dict(
            conn.execute(
                "SELECT query_id, COUNT(*) FROM observations WHERE batch_id=? GROUP BY query_id",
                (batch["batch_id"],),
            )
        )
    assert len(counts) == intents * 3
    assert all(count == (2 if query_id.endswith("_0") else 1) for query_id, count in counts.items())
