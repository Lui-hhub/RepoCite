from __future__ import annotations

import difflib
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from repocite import db
from repocite.core.common import RepoCiteError, digest, now, read_json, write_json
from repocite.core.github import public_github_client
from repocite.core.measure import (
    batch_row,
    batch_runner_identity_hash,
    create_batch,
    ensure_comparable,
    execute_batch,
    export_manual,
    read_observation,
)
from repocite.core.parsers import score
from repocite.core.url_matcher import classify_url, normalize_url, surface_kind
from repocite.core.workspace import Workspace, git
from repocite.models import Proposal, RunnerConfig, RunnerResult


def load_extra_sources(workspace: Workspace, new_sources: list[str] | None = None) -> list[str]:
    """Load and merge declared extra official sources from snapshot, extra_sources.json, and CLI args."""
    snapshot = workspace.snapshot
    combined: list[str] = list(snapshot.get("extra_sources") or [])
    extra_path = workspace.artifact("extra_sources.json")
    if extra_path.is_file():
        combined.extend(read_json(extra_path).get("extra_sources") or [])
    for src in new_sources or []:
        norm = normalize_url(src)
        if not norm:
            raise RepoCiteError(f"Invalid --extra-source / --source-url: {src}")
        combined.append(norm)
    deduped: list[str] = []
    seen: set[str] = set()
    for url in combined:
        norm = normalize_url(url)
        if norm and norm not in seen:
            seen.add(norm)
            deduped.append(norm)
    return deduped


def check_indexation(
    workspace: Workspace,
    runner_name: str,
    config: RunnerConfig,
    *,
    extra_sources: list[str] | None = None,
    export: Path | None = None,
    progress=None,
) -> dict:
    """Run lightweight target-aware site: probes to check search indexation per surface."""
    snapshot = workspace.snapshot
    repo_id = workspace.run["repo_id"]
    all_extra = load_extra_sources(workspace, extra_sources)
    if extra_sources:
        write_json(workspace.artifact("extra_sources.json"), {"extra_sources": all_extra})

    targets: list[tuple[str, str, str]] = [
        (
            "repo_home",
            f"https://github.com/{repo_id}",
            f"Check live search indexation for site:github.com/{repo_id}. "
            "List matching URLs and quote visible snippets if indexed; say not indexed if no results.",
        )
    ]
    candidate_surfaces: list[str] = []
    if workspace.run.get("docs_url"):
        candidate_surfaces.append(workspace.run["docs_url"])
    hp = (snapshot.get("github_metadata") or {}).get("homepage")
    if hp and normalize_url(hp):
        candidate_surfaces.append(hp)
    candidate_surfaces.extend(all_extra)

    seen_targets = {targets[0][1]}
    for raw_url in candidate_surfaces:
        norm = normalize_url(raw_url)
        if not norm or norm in seen_targets:
            continue
        seen_targets.add(norm)
        parsed = urlsplit(norm)
        site_target = f"{parsed.netloc}{parsed.path.rstrip('/')}"
        targets.append(
            (
                surface_kind(norm),
                norm,
                f"Check live search indexation for site:{site_target}. "
                "List matching URLs and quote visible snippets if indexed; say not indexed if no results.",
            )
        )
        if len(targets) >= 3:
            break

    batch = create_batch(
        workspace,
        runner_name,
        config,
        "probe",
        0,
        probe_queries=[q for _, _, q in targets],
    )
    workspace.audit(
        "index_check",
        "probe_created",
        {"batch_id": batch["batch_id"], "surfaces": [url for _, url, _ in targets]},
    )
    if config.kind == "manual":
        pack = export_manual(
            workspace,
            batch["batch_id"],
            export or workspace.artifact(f"batches/{batch['batch_id']}_pack.json"),
        )
        return {**pack, "next": "Import manual index-check probe results via import-results"}

    execute_batch(workspace, batch["batch_id"], progress)
    with workspace.connection() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM observations WHERE batch_id=? ORDER BY rowid", (batch["batch_id"],)
            )
        ]

    surfaces: list[dict] = []
    for (kind, url, _), row in zip(targets, rows, strict=False):
        if row["status"] != "ok" or row["searched"] == 0 or row["searched"] is None:
            surfaces.append({"kind": kind, "url": url, "status": "unknown", "matched_urls": []})
            continue
        parsed_res = RunnerResult.model_validate(read_observation(workspace, row)["parsed_result"])
        matched: list[str] = []
        target_parsed = urlsplit(url)
        target_prefix = target_parsed.path.rstrip("/")
        for src in parsed_res.sources:
            norm_src = normalize_url(src.url)
            if not norm_src:
                continue
            if kind == "repo_home":
                m = classify_url(norm_src, repo_id, workspace.run.get("docs_url"))
                if m and m.page_type in {"repo_home", "repo_doc", "official_docs"}:
                    matched.append(norm_src)
            else:
                src_parsed = urlsplit(norm_src)
                if src_parsed.netloc == target_parsed.netloc and (
                    not target_prefix
                    or src_parsed.path == target_prefix
                    or src_parsed.path.startswith(target_prefix + "/")
                ):
                    matched.append(norm_src)
        surfaces.append(
            {
                "kind": kind,
                "url": url,
                "status": "indexed_observed" if matched else "not_observed",
                "matched_urls": matched[:5],
            }
        )

    payload = {
        "run_id": workspace.run_id,
        "batch_id": batch["batch_id"],
        "runner_name": runner_name,
        "checked_at": now(),
        "repo_indexed": bool(surfaces and surfaces[0]["status"] == "indexed_observed"),
        "surfaces": surfaces,
    }
    write_json(workspace.artifact("index_check.json"), payload)
    workspace.audit("index_check", "checked", payload)
    return payload


def verified_proposal(
    workspace: Workspace, change_id: str | None = None
) -> tuple[dict, Proposal, dict]:
    with workspace.connection() as conn:
        if change_id:
            row = conn.execute(
                "SELECT * FROM proposals WHERE run_id=? AND change_id=?",
                (workspace.run_id, change_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM proposals WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
                (workspace.run_id,),
            ).fetchone()
        if not row:
            raise RepoCiteError("Verify a proposal before evaluation")
        events = conn.execute(
            "SELECT detail_json FROM audit_events WHERE run_id=? AND stage='proposal' AND action='verified' ORDER BY event_id DESC",
            (workspace.run_id,),
        ).fetchall()
    record = dict(row)
    receipt = next(
        (json.loads(e[0]) for e in events if json.loads(e[0])["change_id"] == record["change_id"]),
        None,
    )
    path = Path(record["proposal_json_path"])
    if not receipt or digest(path.read_bytes()) != receipt["proposal_sha256"]:
        raise RepoCiteError("Verified proposal was modified after verification")
    if (
        record["diff_path"]
        and digest(Path(record["diff_path"]).read_bytes()) != receipt["diff_sha256"]
    ):
        raise RepoCiteError("Verified diff was modified after verification")
    proposal = Proposal.model_validate(read_json(path))
    if proposal.status == "no_actionable_gap":
        raise RepoCiteError("This proposal records no_actionable_gap; no publication to evaluate")
    return record, proposal, receipt


def source_updated(
    workspace: Workspace,
    proposal: Proposal,
    receipt: dict,
    commit: str,
    metadata_updated: bool = False,
    client: httpx.Client | None = None,
) -> dict:
    # Require a concrete commit object, not a mutable ref or a command-line option.
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit):
        raise RepoCiteError("--commit must be a published Git commit SHA (7–40 hex characters)")
    commit = git(workspace.root, "rev-parse", "--verify", f"{commit}^{{commit}}")
    for name, expected in receipt["expected_hashes"].items():
        # git() strips trailing whitespace; inspect exact blob bytes instead.
        import subprocess

        blob = subprocess.run(
            ["git", "show", f"{commit}:{name}"], cwd=workspace.root, capture_output=True, timeout=30
        )
        if blob.returncode or digest(blob.stdout) != expected:
            raise RepoCiteError(
                f"Published commit does not contain the verified replacement: {name}"
            )
    own_client = client is None
    client = client or public_github_client()
    detail = {"source_updated": "unknown", "commit": commit, "files": {}, "metadata": {}}
    repo_id = workspace.run["repo_id"]
    try:
        meta_response = client.get(f"https://api.github.com/repos/{repo_id}")
        meta_response.raise_for_status()
        metadata = meta_response.json()
        branch = metadata["default_branch"]
        published = client.get(f"https://api.github.com/repos/{repo_id}/commits/{commit}")
        if published.status_code == 404:
            detail["source_updated"] = "false"
            detail["reason"] = "commit_not_public"
            return detail
        published.raise_for_status()
        # A commit reachable on a side branch is not a published update of the default branch.
        ancestry = client.get(
            f"https://api.github.com/repos/{repo_id}/compare/{commit}...{quote(branch, safe='')}"
        )
        ancestry.raise_for_status()
        if ancestry.json().get("status") not in {"identical", "ahead"}:
            detail["source_updated"] = "false"
            detail["reason"] = "commit_not_on_default_branch"
            return detail
        for name, expected in receipt["expected_hashes"].items():
            encoded = quote(name, safe="/")
            current = client.get(
                f"https://raw.githubusercontent.com/{repo_id}/{quote(branch, safe='')}/{encoded}"
            )
            current.raise_for_status()
            pinned = client.get(f"https://raw.githubusercontent.com/{repo_id}/{commit}/{encoded}")
            pinned.raise_for_status()
            detail["files"][name] = (
                digest(current.content) == expected and digest(pinned.content) == expected
            )
        if metadata_updated:
            for suggestion in proposal.metadata_suggestions:
                value = metadata.get(suggestion.field)
                detail["metadata"][suggestion.field] = (
                    set(value or []) == set(suggestion.value)
                    if suggestion.field == "topics"
                    else value == suggestion.value
                )
        checks = list(detail["files"].values()) + list(detail["metadata"].values())
        detail["source_updated"] = "true" if checks and all(checks) else "false"
        if not checks:
            detail["reason"] = "metadata_only_proposal_requires_--metadata-updated"
    except httpx.HTTPStatusError as exc:
        detail["reason"] = (
            f"Source endpoint returned HTTP {exc.response.status_code}: {exc.request.url}"
        )
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        detail["reason"] = f"Cannot verify source: {type(exc).__name__}"
    finally:
        if own_client:
            client.close()
    return detail


def phrases(proposal: Proposal, *, include_metadata: bool = True) -> tuple[list[str], list[str]]:
    added = []
    removed = []
    ordered = sorted(proposal.doc_edits, key=lambda e: 0 if e.action == "edit" else 1)
    for edit in ordered:
        for line in difflib.ndiff(edit.old_text.splitlines(), edit.new_text.splitlines()):
            if line.startswith(("+ ", "- ")):
                text = re.sub(r"^[#>*\s-]+", "", line[2:]).strip()
                if not 12 <= len(text) <= 240 or re.search(r"https?://|^```|^~~~|^\$|^\|", text):
                    continue
                text = re.sub(r"[`*_]", "", text)
                phrase = text[:120].rsplit(" ", 1)[0] if len(text) > 120 else text
                (added if line.startswith("+ ") else removed).append(phrase)
    for item in proposal.metadata_suggestions if include_metadata else []:
        if item.field == "description":
            added.append(str(item.value)[:120])
    return list(dict.fromkeys(added))[:2], list(dict.fromkeys(removed))[:2]


def version_evidence(
    workspace: Workspace, batch_id: str, added: list[str], removed: list[str]
) -> str:
    with workspace.connection() as conn:
        observations = conn.execute(
            "SELECT * FROM observations WHERE batch_id=? AND status='ok'", (batch_id,)
        ).fetchall()
    seen_new = False
    seen_old = False
    for row in observations:
        raw = read_observation(workspace, row)
        parsed = RunnerResult.model_validate(raw["parsed_result"])
        metrics = score(parsed, workspace.run["repo_id"], workspace.run["docs_url"])
        if parsed.searched is not True or not metrics["target_in_sources"]:
            continue
        # This is a soft observation of the returned answer, never proof of index state.
        # Discard lines merely repeating the question; quoted source content may count.
        answer = "\n".join(line for line in parsed.answer.splitlines() if "site:" not in line)
        seen_new |= any(p in answer for p in added)
        seen_old |= any(p in answer for p in removed) and not any(p in answer for p in added)
    if seen_new and not seen_old:
        return "new_observed"
    if seen_old and not seen_new:
        return "old_observed"
    return "unknown"


def evaluate(
    workspace: Workspace,
    runner_name: str,
    config: RunnerConfig,
    *,
    commit: str | None = None,
    change_id: str | None = None,
    metadata_updated: bool = False,
    force_eval: bool = False,
    decision: str | None = None,
    intents: list[str] | None = None,
    recheck: bool = False,
    export: Path | None = None,
    probe_batch: str | None = None,
    extra_sources: list[str] | None = None,
    choose=None,
    progress=None,
) -> dict:
    if extra_sources:
        merged_sources = load_extra_sources(workspace, extra_sources)
        write_json(workspace.artifact("extra_sources.json"), {"extra_sources": merged_sources})
        workspace.audit("evaluate", "sources_registered", {"extra_sources": merged_sources})
    baseline = ensure_comparable(workspace, runner_name, config)
    if recheck:
        if not intents:
            raise RepoCiteError("--recheck requires --intents")
        batch = create_batch(
            workspace, runner_name, config, "recheck", baseline["repeats"], intents
        )
        workspace.audit(
            "evaluate",
            "recheck",
            {"batch_id": batch["batch_id"], "baseline_batch": baseline["batch_id"]},
        )
        if config.kind == "manual":
            return export_manual(
                workspace,
                batch["batch_id"],
                export or workspace.artifact(f"batches/{batch['batch_id']}_pack.json"),
            )
        return execute_batch(workspace, batch["batch_id"], progress)
    if not commit:
        raise RepoCiteError("--commit is required for publication evaluation")
    record, proposal, receipt = verified_proposal(workspace, change_id)
    if proposal.metadata_suggestions and not metadata_updated:
        print(
            "Warning: verified proposal includes GitHub metadata_suggestions, "
            "but --metadata-updated was not passed; remote description/topics are not verified.",
            file=sys.stderr,
        )
    checked = source_updated(workspace, proposal, receipt, commit, metadata_updated)
    with workspace.connection() as conn:
        conn.execute(
            "UPDATE proposals SET published_commit=?, metadata_updated=?, source_updated=?, published_at=? WHERE run_id=? AND change_id=?",
            (
                checked["commit"],
                int(metadata_updated),
                checked["source_updated"],
                now(),
                workspace.run_id,
                proposal.change_id,
            ),
        )
        db.event(
            conn,
            workspace.run_id,
            "evaluate",
            "source_checked",
            {"change_id": proposal.change_id, **checked},
        )
    if checked["source_updated"] != "true":
        raise RepoCiteError(
            f"Source update not verified ({checked['source_updated']}); evaluation stopped. {checked.get('reason', '')}"
        )
    added, removed = phrases(proposal, include_metadata=metadata_updated)
    evidence = "unknown"
    probe_id = None
    if added:
        if probe_batch:
            probe = batch_row(workspace, probe_batch)
            if (
                probe["phase"] != "probe"
                or probe["runner_name"] != runner_name
                or batch_runner_identity_hash(probe) != batch_runner_identity_hash(baseline)
            ):
                raise RepoCiteError(
                    "--probe-batch must match this run and runner's probe configuration"
                )
            with workspace.connection() as conn:
                probe_event = conn.execute(
                    "SELECT 1 FROM audit_events WHERE run_id=? AND action='probe_created' AND detail_json=?",
                    (
                        workspace.run_id,
                        json.dumps(
                            {
                                "batch_id": probe_batch,
                                "change_id": proposal.change_id,
                                "commit": checked["commit"],
                            },
                            ensure_ascii=False,
                        ),
                    ),
                ).fetchone()
            if not probe_event:
                raise RepoCiteError("Probe batch belongs to a different publication")
            if probe["total_completed"] != probe["total_planned"]:
                raise RepoCiteError("Complete or import all probe calls before evaluation")
        else:
            questions = [
                f'Check live web sources for site:github.com/{workspace.run["repo_id"]} "{phrase}". '
                "Quote the wording actually visible in the source and link it; say if not observable."
                for phrase in added
            ]
            probe = create_batch(
                workspace, runner_name, config, "probe", 0, probe_queries=questions
            )
            workspace.audit(
                "evaluate",
                "probe_created",
                {
                    "batch_id": probe["batch_id"],
                    "change_id": proposal.change_id,
                    "commit": checked["commit"],
                },
            )
            if config.kind == "manual":
                pack = export_manual(
                    workspace,
                    probe["batch_id"],
                    export or workspace.artifact(f"batches/{probe['batch_id']}_pack.json"),
                )
                return {
                    **pack,
                    "next": "Import probe results, then repeat evaluate with --probe-batch <batch_id>",
                }
            execute_batch(workspace, probe["batch_id"], progress)
        probe_id = probe["batch_id"]
        evidence = version_evidence(workspace, probe_id, added, removed)
    with workspace.connection() as conn:
        conn.execute(
            "UPDATE proposals SET search_version_evidence=? WHERE run_id=? AND change_id=?",
            (evidence, workspace.run_id, proposal.change_id),
        )
        db.event(
            conn,
            workspace.run_id,
            "evaluate",
            "version_observed",
            {"probe_batch": probe_id, "evidence": evidence},
        )
    if force_eval:
        decision = "full"
    elif evidence == "new_observed":
        decision = "full"
    elif evidence == "old_observed":
        decision = "defer"
    elif decision is None:
        decision = choose() if choose else "defer"
    if decision == "defer":
        with workspace.connection() as conn:
            db.state(conn, workspace.run_id, "pending_observation")
            db.event(conn, workspace.run_id, "evaluate", "deferred", {"evidence": evidence})
        return {
            "status": "pending_observation",
            "search_version_evidence": evidence,
            "probe_batch": probe_id,
            "message": "本次探针未观察到新版，不等于确认未收录。",
        }
    selected = None
    if decision == "affected":
        selected = sorted({intent for edit in proposal.doc_edits for intent in edit.intent_ids})
        if not selected:
            raise RepoCiteError("No affected intents are declared; choose a full evaluation")
    elif decision != "full":
        raise RepoCiteError("--decision must be defer, affected, or full")
    if intents:
        raise RepoCiteError(
            "Use --decision affected for publication evaluation; --intents is for --recheck"
        )
    batch = create_batch(workspace, runner_name, config, "post_eval", baseline["repeats"], selected)
    with workspace.connection() as conn:
        conn.execute(
            "UPDATE proposals SET eval_batch_id=?, evaluated_at=? WHERE run_id=? AND change_id=?",
            (batch["batch_id"], now(), workspace.run_id, proposal.change_id),
        )
        db.event(
            conn,
            workspace.run_id,
            "evaluate",
            "post_created",
            {
                "batch_id": batch["batch_id"],
                "change_id": proposal.change_id,
                "runner_name": runner_name,
                "decision": decision,
                "force": force_eval,
            },
        )
    if config.kind == "manual":
        return export_manual(
            workspace,
            batch["batch_id"],
            export or workspace.artifact(f"batches/{batch['batch_id']}_pack.json"),
        )
    return {
        **execute_batch(workspace, batch["batch_id"], progress),
        "search_version_evidence": evidence,
    }
