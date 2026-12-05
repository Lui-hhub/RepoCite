from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError

from repocite import db
from repocite.core.common import (
    RepoCiteError,
    digest,
    json_digest,
    new_id,
    now,
    read_json,
    safe_id,
    write_json,
)
from repocite.core.isolation import PROMPT_TEMPLATE, Execution, execute
from repocite.core.parsers import extract_urls, parse_output, score
from repocite.core.url_matcher import normalize_url
from repocite.core.validators import frozen_queries, query_leaks
from repocite.core.workspace import Workspace
from repocite.models import ManualImport, RunnerConfig, RunnerResult


@contextmanager
def batch_lock(workspace: Workspace, batch_id: str):
    # Kernel locks release on a crash; no stale lock files can strand a batch.
    import fcntl

    with workspace.artifact(f"batches/{safe_id(batch_id)}.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RepoCiteError("This batch is already running in another process") from exc
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def batch_row(workspace: Workspace, batch_id: str) -> dict:
    with workspace.connection() as conn:
        row = conn.execute(
            "SELECT * FROM eval_batches WHERE run_id=? AND batch_id=?",
            (workspace.run_id, batch_id),
        ).fetchone()
    if not row:
        raise RepoCiteError(f"Batch not found for this run: {batch_id}")
    return dict(row)


def latest_baseline(workspace: Workspace, runner_name: str) -> dict:
    with workspace.connection() as conn:
        row = conn.execute(
            "SELECT * FROM eval_batches WHERE run_id=? AND runner_name=? AND phase='baseline' "
            "ORDER BY rowid DESC LIMIT 1",
            (workspace.run_id, runner_name),
        ).fetchone()
    if not row:
        raise RepoCiteError(f"No baseline exists for runner {runner_name}")
    return dict(row)


def runner_identity_hash(config: RunnerConfig) -> str:
    """Hash runner behavior fields while allowing concurrency/timeout tuning across phases."""
    return json_digest(config.model_dump(exclude={"concurrency", "timeout_seconds"}))


def batch_runner_identity_hash(batch: dict) -> str:
    return runner_identity_hash(RunnerConfig.model_validate_json(batch["config_json"]))


def ensure_comparable(workspace: Workspace, runner_name: str, config: RunnerConfig) -> dict:
    baseline = latest_baseline(workspace, runner_name)
    if baseline["total_completed"] != baseline["total_planned"]:
        raise RepoCiteError("Complete the baseline successfully before evaluation")
    if batch_runner_identity_hash(baseline) != runner_identity_hash(config):
        raise RepoCiteError(
            "Runner configuration differs from baseline; restore its original config"
        )
    if baseline["prompt_hash"] != digest(PROMPT_TEMPLATE):
        raise RepoCiteError("Prompt template differs from baseline; comparison would be invalid")
    if baseline["query_set_hash"] != json_digest(frozen_queries(workspace)):
        raise RepoCiteError("Frozen queries differ from baseline")
    return baseline


def _batch_queries(workspace: Workspace, phase: str, is_probe: bool) -> list[dict]:
    if is_probe and phase == "probe":
        with workspace.connection() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM queries WHERE run_id=? ORDER BY rowid", (workspace.run_id,)
                ).fetchall()
            ]
    return frozen_queries(workspace)


def create_batch(
    workspace: Workspace,
    runner_name: str,
    config: RunnerConfig,
    phase: str = "baseline",
    repeats: int = 1,
    intents: list[str] | None = None,
    probe_queries: list[str] | None = None,
) -> dict:
    if repeats < 0 or repeats > 20:
        raise RepoCiteError("--repeats must be between 0 and 20 (extra representative calls)")
    if phase not in {"baseline", "probe", "post_eval", "recheck"}:
        raise RepoCiteError(f"Invalid phase {phase}")
    safe_id(runner_name)
    queries = _batch_queries(workspace, phase, bool(probe_queries))
    selected = (
        []
        if probe_queries and phase == "probe"
        else [q for q in queries if not intents or q["intent_id"] in intents]
    )
    if intents and set(intents) - {q["intent_id"] for q in queries}:
        raise RepoCiteError("Unknown intent selection")
    if not selected and not probe_queries:
        raise RepoCiteError("No queries selected")
    if phase != "probe":
        if config.kind == "cli" and not any(
            token in argument
            for argument in config.command
            for token in ("{query}", "{prompt}", "{prompt_file}")
        ):
            raise RepoCiteError("Runner command must pass {query}, {prompt}, or {prompt_file}")
        for argument in config.command:
            if str(workspace.root) in argument:
                raise RepoCiteError("Runner command references the target repository path")
            leaks = query_leaks(
                argument, workspace.run["repo_id"], workspace.snapshot["forbidden_terms"]
            )
            if any(leak != "URL" for leak in leaks):
                raise RepoCiteError(
                    "Runner command contains target identity; use a neutral template"
                )
        for query in selected:
            leaked = query_leaks(
                query["query_text"], workspace.run["repo_id"], workspace.snapshot["forbidden_terms"]
            )
            if leaked:
                raise RepoCiteError(f"Frozen query leaks target identity: {leaked}")
    calls = []
    if probe_queries:
        if phase != "probe":
            raise RepoCiteError("Target-aware probe questions cannot be used for blind measurement")
        calls = [(None, query, 1) for query in probe_queries]
    else:
        for query in selected:
            for index in range(1, 2 + (repeats if query["is_representative"] else 0)):
                calls.append((query["query_id"], query["query_text"], index))
    batch_id = new_id("batch")
    batch = {
        "batch_id": batch_id,
        "run_id": workspace.run_id,
        "phase": phase,
        "runner_name": runner_name,
        "runner_command_hash": runner_identity_hash(config),
        "total_planned": len(calls),
        "created_at": now(),
        "config_json": json.dumps(config.model_dump()),
        "prompt_hash": digest(PROMPT_TEMPLATE),
        "query_set_hash": json_digest(queries),
        "selection_json": json.dumps(intents or []),
        "repeats": repeats,
    }
    with workspace.connection() as conn:
        # Serialize competing baseline creators before checking for duplicates.
        conn.execute("BEGIN IMMEDIATE")
        if (
            phase == "baseline"
            and conn.execute(
                "SELECT 1 FROM eval_batches WHERE run_id=? AND runner_name=? AND phase='baseline'",
                (workspace.run_id, runner_name),
            ).fetchone()
        ):
            raise RepoCiteError(
                "A baseline already exists for this runner. Use resume or a new run."
            )
        db.insert(conn, "eval_batches", batch)
        for query_id, text, index in calls:
            db.insert(
                conn,
                "observations",
                {
                    "call_id": new_id("call"),
                    "run_id": workspace.run_id,
                    "batch_id": batch_id,
                    "phase": phase,
                    "runner_name": runner_name,
                    "query_id": query_id,
                    "query_text": text,
                    "repeat_index": index,
                    "status": "pending_manual" if config.kind == "manual" else "pending",
                    "executed_at": now(),
                },
            )
        db.event(conn, workspace.run_id, "measure", "batch_created", batch)
    return batch_row(workspace, batch_id)


def _refresh(conn, workspace: Workspace, batch_id: str) -> None:
    counts = dict(
        conn.execute(
            "SELECT status, COUNT(*) FROM observations WHERE batch_id=? GROUP BY status",
            (batch_id,),
        ).fetchall()
    )
    completed = counts.get("ok", 0)
    failed = counts.get("failed", 0) + counts.get("timeout", 0)
    pending = counts.get("pending", 0) + counts.get("pending_manual", 0)
    conn.execute(
        "UPDATE eval_batches SET total_completed=?, total_failed=?, completed_at=? WHERE batch_id=?",
        (completed, failed, now() if not pending else None, batch_id),
    )
    row = conn.execute("SELECT * FROM eval_batches WHERE batch_id=?", (batch_id,)).fetchone()
    if completed == row["total_planned"]:
        if row["phase"] == "baseline":
            # Adding another runner should not regress an already evaluated workflow.
            current = conn.execute(
                "SELECT status FROM runs WHERE run_id=?", (workspace.run_id,)
            ).fetchone()[0]
            if current in {"queries_frozen", "baselined"}:
                db.state(conn, workspace.run_id, "baselined")
        elif row["phase"] in {"post_eval", "recheck"}:
            db.state(conn, workspace.run_id, "evaluated")


def read_observation(workspace: Workspace, observation) -> dict:
    """Read an observation only if its raw bytes still match the append-only receipt."""
    path = Path(observation["raw_output_path"])
    if not path.resolve().is_relative_to(workspace.artifact("raw").resolve()):
        raise RepoCiteError("Raw observation path is outside this run's evidence directory")
    data = path.read_bytes()
    with workspace.connection() as conn:
        events = conn.execute(
            "SELECT detail_json FROM audit_events WHERE run_id=? AND stage='measure' "
            "AND action='observation_saved' ORDER BY event_id DESC",
            (workspace.run_id,),
        ).fetchall()
    receipt = next(
        (
            item
            for event in events
            if (item := json.loads(event[0])).get("call_id") == observation["call_id"]
        ),
        None,
    )
    if not receipt or digest(data) != receipt.get("raw_sha256"):
        raise RepoCiteError(
            f"Raw observation differs from its audit receipt: {observation['call_id']}"
        )
    try:
        raw = json.loads(data)
    except ValueError as exc:
        raise RepoCiteError("Raw observation is not valid JSON") from exc
    if any(
        raw.get(key) != observation[key] for key in ("call_id", "batch_id", "query_text", "status")
    ):
        raise RepoCiteError("Raw observation does not match its ledger record")
    return raw


def _persist(workspace: Workspace, observation: dict, raw: dict, path: Path) -> None:
    if any(raw.get(key) != observation[key] for key in ("call_id", "batch_id", "query_text")):
        raise RepoCiteError("Raw observation does not match the immutable call plan")
    parsed = RunnerResult.model_validate(raw["parsed_result"]) if raw.get("parsed_result") else None
    snapshot = workspace.snapshot
    metrics = (
        score(
            parsed,
            workspace.run["repo_id"],
            workspace.run["docs_url"],
            project_name_ambiguous=snapshot.get("project_name_ambiguous", False),
            extra_sources=snapshot.get("extra_sources") or [],
        )
        if parsed
        else {}
    )
    values = {
        "status": raw["status"],
        "raw_output_path": str(path),
        "duration_ms": raw["duration_ms"],
        "executed_at": raw["executed_at"],
        **metrics,
    }
    with workspace.connection() as conn:
        assignments = ", ".join(f"{key}=?" for key in values)
        updated = conn.execute(
            f"UPDATE observations SET {assignments} WHERE call_id=? AND status!='ok'",
            (*values.values(), observation["call_id"]),
        )
        if updated.rowcount:
            db.event(
                conn,
                workspace.run_id,
                "measure",
                "observation_saved",
                {
                    "call_id": observation["call_id"],
                    "batch_id": observation["batch_id"],
                    "raw_sha256": digest(path.read_bytes()),
                    "status": raw["status"],
                    "provenance": raw.get("provenance", "cli"),
                },
            )
        _refresh(conn, workspace, observation["batch_id"])


def _capture(observation: dict, config: RunnerConfig, root: Path) -> dict:
    try:
        result: Execution = execute(config, observation["query_text"], root)
    except (RepoCiteError, OSError) as exc:
        result = Execution("", str(exc), None, "failed", 0)
    parsed = None
    error = None
    status = result.status
    if status == "ok":
        try:
            parsed = parse_output(result.stdout, config.parser).model_dump()
        except (RepoCiteError, ValidationError, ValueError) as exc:
            status = "failed"
            error = str(exc)
    return {
        "call_id": observation["call_id"],
        "batch_id": observation["batch_id"],
        "query_text": observation["query_text"],
        "stdout": result.stdout,
        "stderr": result.stderr,
        "returncode": result.returncode,
        "status": status,
        "parse_error": error,
        "duration_ms": result.duration_ms,
        "executed_at": now(),
        "parsed_result": parsed,
        "cwd_outside_repo": result.cwd_outside_repo,
        "provenance": "cli",
    }


def execute_batch(workspace: Workspace, batch_id: str, progress=None) -> dict:
    batch = batch_row(workspace, batch_id)
    config = RunnerConfig.model_validate_json(batch["config_json"])
    if config.kind == "manual":
        raise RepoCiteError("Manual batch: export tasks and use import-results")
    if batch["prompt_hash"] != digest(PROMPT_TEMPLATE):
        raise RepoCiteError("Cannot resume a batch after the prompt template changed")
    with workspace.connection() as conn:
        is_probe_only = (
            batch["phase"] == "probe"
            and conn.execute(
                "SELECT 1 FROM observations WHERE batch_id=? AND query_id IS NOT NULL",
                (batch_id,),
            ).fetchone()
            is None
        )
    if batch["query_set_hash"] != json_digest(
        _batch_queries(workspace, batch["phase"], is_probe_only)
    ):
        raise RepoCiteError("Cannot resume a batch after its frozen queries changed")
    with batch_lock(workspace, batch_id):
        with workspace.connection() as conn:
            observations = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM observations WHERE batch_id=? AND status!='ok' ORDER BY rowid",
                    (batch_id,),
                )
            ]
        remaining = []
        for obs in observations:
            canonical = workspace.artifact(f"raw/obs_{obs['call_id']}.json")
            if canonical.exists():
                # Recover the write-file/commit-DB crash window without another paid call.
                raw = read_json(canonical)
                if (
                    raw.get("call_id") != obs["call_id"]
                    or raw.get("query_text") != obs["query_text"]
                    or raw.get("status") != "ok"
                ):
                    raise RepoCiteError("Raw recovery record does not match the planned call")
                _persist(workspace, obs, raw, canonical)
            else:
                remaining.append(obs)
        with ThreadPoolExecutor(max_workers=config.concurrency) as pool:
            jobs = {pool.submit(_capture, obs, config, workspace.root): obs for obs in remaining}
            for future in as_completed(jobs):
                obs = jobs[future]
                raw = future.result()
                suffix = "" if raw["status"] == "ok" else "_" + new_id("attempt")
                path = workspace.artifact(f"raw/obs_{obs['call_id']}{suffix}.json")
                write_json(path, raw, exclusive=True)
                _persist(workspace, obs, raw, path)
                if progress:
                    progress(obs, raw)
    return batch_row(workspace, batch_id)


def export_manual(workspace: Workspace, batch_id: str, destination: Path) -> dict:
    batch = batch_row(workspace, batch_id)
    if RunnerConfig.model_validate_json(batch["config_json"]).kind != "manual":
        raise RepoCiteError("Only manual batches can be exported")
    with workspace.connection() as conn:
        rows = conn.execute(
            "SELECT call_id, query_text FROM observations WHERE batch_id=? AND status!='ok' ORDER BY rowid",
            (batch_id,),
        ).fetchall()
    # No run_id, target name, project path, prior answers, or full query set in any single task.
    tasks = [
        {
            "call_id": row["call_id"],
            "query_text": row["query_text"],
            "prompt": PROMPT_TEMPLATE.format(query=row["query_text"]),
        }
        for row in rows
    ]
    pack = {
        "batch_id": batch_id,
        "instructions": (
            "Give EACH task to a separate fresh context with no repository files or prior history. "
            "Never paste this entire task pack into one conversation. Preserve the complete raw output. "
            "Use searched=null when tool activity is not observable."
        ),
        "tasks": tasks,
    }
    task_dir = destination.parent / (destination.stem + "_tasks")
    previous_files = []
    if destination.exists():
        previous = read_json(destination)
        if (
            not isinstance(previous, dict)
            or not isinstance(previous.get("tasks"), list)
            or "batch_id" not in previous
        ):
            raise RepoCiteError(
                "Export destination is not a RepoCite task pack; choose another path"
            )
        for task in previous["tasks"]:
            if not isinstance(task, dict) or not isinstance(task.get("call_id"), str):
                raise RepoCiteError("Previous task pack is malformed; choose another export path")
            previous_file = task_dir / f"{safe_id(task['call_id'])}.json"
            if previous_file.exists():
                if read_json(previous_file) != task:
                    raise RepoCiteError(
                        "An exported task file was edited; choose another export path"
                    )
                previous_files.append(previous_file)
    # Remove only unchanged task files recorded in the previous manifest. Completed tasks
    # must not remain in a re-exported directory where a person could accidentally rerun them.
    for previous_file in previous_files:
        previous_file.unlink()
    write_json(destination, pack)
    task_dir.mkdir(exist_ok=True)
    for task in tasks:
        write_json(task_dir / f"{task['call_id']}.json", task)
    workspace.audit("manual", "exported", {"batch_id": batch_id, "tasks": len(tasks)})
    return {
        "batch_id": batch_id,
        "export": str(destination.resolve()),
        "task_directory": str(task_dir.resolve()),
        "tasks": len(tasks),
    }


def import_results(workspace: Workspace, batch_id: str, source: Path) -> dict:
    document = ManualImport.model_validate(read_json(source))
    batch = batch_row(workspace, batch_id)
    if document.batch_id != batch_id:
        raise RepoCiteError("Import batch_id does not match --batch")
    if RunnerConfig.model_validate_json(batch["config_json"]).kind != "manual":
        raise RepoCiteError("Cannot manually import into a CLI batch")
    if len({item.call_id for item in document.results}) != len(document.results):
        raise RepoCiteError("Duplicate call_ids in manual import")
    with batch_lock(workspace, batch_id):
        with workspace.connection() as conn:
            planned = {
                row["call_id"]: dict(row)
                for row in conn.execute(
                    "SELECT * FROM observations WHERE batch_id=?",
                    (batch_id,),
                )
            }
        for item in document.results:
            obs = planned.get(item.call_id)
            if not obs or obs["query_text"] != item.query_text:
                raise RepoCiteError(
                    f"Imported call or query does not match the plan: {item.call_id}"
                )
            if obs["status"] == "ok":
                raise RepoCiteError(f"Cannot overwrite a completed observation: {item.call_id}")
            if not item.raw_output.strip() or item.result.answer not in item.raw_output:
                raise RepoCiteError("Manual raw_output must preserve the final answer verbatim")
            visible = {
                normalize_url(url) for url in extract_urls(item.raw_output.replace("\\/", "/"))
            }
            if any(normalize_url(source.url) not in visible for source in item.result.sources):
                raise RepoCiteError("Manual sources must appear in the preserved raw_output")
        for item in document.results:
            raw = {
                "call_id": item.call_id,
                "batch_id": batch_id,
                "query_text": item.query_text,
                "stdout": item.raw_output,
                "stderr": "",
                "returncode": None,
                "status": "ok",
                "parsed_result": item.result.model_dump(),
                "duration_ms": item.duration_ms,
                "executed_at": now(),
                "provenance": "manual_unverified_isolation",
            }
            path = workspace.artifact(f"raw/obs_{item.call_id}.json")
            if path.exists():
                previous = read_json(path)
                if previous["parsed_result"] != raw["parsed_result"]:
                    raise RepoCiteError("Conflicting raw recovery file for manual result")
                raw = previous
            else:
                write_json(path, raw, exclusive=True)
            _persist(workspace, planned[item.call_id], raw, path)
    return batch_row(workspace, batch_id)
