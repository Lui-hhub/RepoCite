from __future__ import annotations

import difflib
import json
import re
import subprocess
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

from repocite import db
from repocite.core.common import (
    RepoCiteError,
    digest,
    now,
    read_json,
    safe_file,
    safe_id,
    write_json,
)
from repocite.core.markdown import validate_documents
from repocite.core.workspace import Workspace, git
from repocite.models import Facts, Proposal, Queries


def whitespace(text: str) -> str:
    return " ".join(text.split())


def unique(values: list[str], label: str) -> None:
    duplicates = [v for v, count in Counter(values).items() if count > 1]
    if duplicates:
        raise RepoCiteError(f"Duplicate {label}: {', '.join(duplicates)}")
    for value in values:
        safe_id(value)


def verify_facts(workspace: Workspace) -> dict:
    path = workspace.artifact("facts.json")
    facts = Facts.model_validate(read_json(path))
    unique([f.fact_id for f in facts.facts], "fact_id")
    hashes = {}
    for fact in facts.facts:
        if fact.status == "unknown":
            continue
        source = safe_file(workspace.root, fact.file)
        data = source.read_bytes()
        if whitespace(fact.quote) not in whitespace(data.decode("utf-8")):
            raise RepoCiteError(f"{fact.fact_id}: quote not found in {fact.file}")
        sha = digest(data)
        initial = workspace.snapshot["file_hashes"].get(fact.file)
        if initial and sha != initial:
            raise RepoCiteError(f"{fact.file} differs from the initialized snapshot")
        hashes[fact.file] = sha
        snapshot_path = workspace.artifact(f"snapshots/{sha}")
        if not snapshot_path.exists():
            snapshot_path.write_bytes(data)
    receipt = {"facts_sha256": digest(path.read_bytes()), "file_hashes": hashes}
    receipt_path = workspace.artifact("facts_verified.json")
    with workspace.connection() as conn:
        frozen = conn.execute(
            "SELECT 1 FROM queries WHERE run_id=?", (workspace.run_id,)
        ).fetchone()
        if frozen and (not receipt_path.exists() or read_json(receipt_path) != receipt):
            raise RepoCiteError("Facts are locked after queries freeze; initialize a new run")
        db.event(conn, workspace.run_id, "facts", "verified", receipt)
        if not frozen:
            db.state(conn, workspace.run_id, "facts_verified")
    write_json(receipt_path, receipt)
    return {
        "verified": sum(f.status == "known" for f in facts.facts),
        "unknown": sum(f.status == "unknown" for f in facts.facts),
    }


def verified_facts(workspace: Workspace, *, check_sources: bool = True) -> Facts:
    path = workspace.artifact("facts.json")
    receipt = read_json(workspace.artifact("facts_verified.json"))
    if digest(path.read_bytes()) != receipt["facts_sha256"]:
        raise RepoCiteError("facts.json changed after verification; run facts verify again")
    with workspace.connection() as conn:
        audit = conn.execute(
            "SELECT detail_json FROM audit_events WHERE run_id=? AND stage='facts' "
            "AND action='verified' ORDER BY event_id DESC LIMIT 1",
            (workspace.run_id,),
        ).fetchone()
    if not audit or json.loads(audit[0]) != receipt:
        raise RepoCiteError("Fact verification receipt does not match the audit ledger")
    if check_sources:
        for name, sha in receipt["file_hashes"].items():
            if digest(safe_file(workspace.root, name).read_bytes()) != sha:
                raise RepoCiteError(f"Fact source changed after verification: {name}")
    return Facts.model_validate(read_json(path))


def query_leaks(text: str, repo_id: str, forbidden: list[str] | None = None) -> list[str]:
    folded = unicodedata.normalize("NFKC", text).casefold()
    compact = re.sub(r"[\W_]", "", folded)
    leaks = []
    for term in [*repo_id.split("/"), *(forbidden or [])]:
        token = unicodedata.normalize("NFKC", term).casefold()
        squashed = re.sub(r"[\W_]", "", token)
        if not squashed:
            continue
        if len(squashed) <= 3 and token.isascii():
            found = bool(re.search(rf"(?<!\w){re.escape(token)}(?!\w)", folded))
        else:
            found = squashed in compact
        if found:
            leaks.append(term)
    if re.search(r"(?:[a-z][a-z0-9+.-]*://|www\.|\b[\w-]+\.(?:com|org|io|dev|net)\b)", folded):
        leaks.append("URL")
    return leaks


def prepare_queries(workspace: Workspace) -> tuple[Queries, int]:
    verified_facts(workspace)
    queries = Queries.model_validate(read_json(workspace.artifact("queries.json")))
    unique([q.query_id for q in queries.queries], "query_id")
    seen = set()
    cleaned = []
    for query in queries.queries:
        safe_id(query.intent_id)
        text = whitespace(query.query_text)
        if not text:
            raise RepoCiteError(f"{query.query_id}: query is empty")
        leaked = query_leaks(text, workspace.run["repo_id"], workspace.snapshot["forbidden_terms"])
        if leaked:
            raise RepoCiteError(f"{query.query_id}: query leaks {', '.join(leaked)}")
        key = unicodedata.normalize("NFKC", text).casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(query.model_copy(update={"query_text": text}))
    intents = defaultdict(list)
    for query in cleaned:
        intents[query.intent_id].append(query)
    for intent_id, group in intents.items():
        if sum(q.is_representative for q in group) != 1:
            raise RepoCiteError(f"{intent_id}: designate exactly one representative query")
        if len({q.intent_label for q in group}) != 1:
            raise RepoCiteError(f"{intent_id}: intent labels must agree")
    return Queries(queries=cleaned), len(queries.queries) - len(cleaned)


def freeze_queries(workspace: Workspace, queries: Queries) -> dict:
    # Always re-read after interactive confirmation, avoiding a check/use gap.
    current, _ = prepare_queries(workspace)
    if current != queries:
        raise RepoCiteError("queries.json changed while waiting for confirmation")
    frozen_path = workspace.artifact("queries_frozen.json")
    with workspace.connection() as conn:
        if conn.execute("SELECT 1 FROM queries WHERE run_id=?", (workspace.run_id,)).fetchone():
            raise RepoCiteError("Queries are already frozen. Start a new run to change them.")
        for q in queries.queries:
            db.insert(
                conn,
                "queries",
                {
                    **q.model_dump(),
                    "is_representative": int(q.is_representative),
                    "run_id": workspace.run_id,
                    "is_frozen": 1,
                    "created_at": now(),
                },
            )
        db.state(conn, workspace.run_id, "queries_frozen")
        db.event(conn, workspace.run_id, "queries", "frozen", queries.model_dump())
    write_json(frozen_path, queries.model_dump(), exclusive=True)
    return {"frozen": len(queries.queries), "version": 1}


def frozen_queries(workspace: Workspace) -> list[dict]:
    with workspace.connection() as conn:
        rows = conn.execute(
            "SELECT * FROM queries WHERE run_id=? ORDER BY rowid",
            (workspace.run_id,),
        ).fetchall()
    if not rows:
        raise RepoCiteError("Freeze queries before measuring")
    return [dict(row) for row in rows]


def markdown_fences(text: str) -> bool:
    opened = None
    for line in text.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if not match:
            continue
        marker, suffix = match.groups()
        if opened is None:
            opened = marker
        elif marker[0] == opened[0] and len(marker) >= len(opened) and not suffix.strip():
            opened = None
    return opened is None


def validate_markdown(root: Path, name: str, old: str, new: str) -> None:
    if "\x00" in new or not markdown_fences(new):
        raise RepoCiteError(f"{name}: unclosed Markdown code fence or NUL character")
    validate_documents(root, {name: old}, {name: new})


def make_diff(name: str, old: str, new: str) -> str:
    lines = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=f"a/{name}",
        tofile=f"b/{name}",
    )
    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines
    )


def verify_proposal(workspace: Workspace, path: Path) -> dict:
    proposal = Proposal.model_validate(read_json(path))
    safe_id(proposal.change_id)
    if (
        proposal.base_commit != workspace.run["base_commit"]
        or git(workspace.root, "rev-parse", "HEAD") != proposal.base_commit
    ):
        raise RepoCiteError("Proposal base_commit does not match HEAD and the run snapshot")
    snapshot = workspace.snapshot
    for name, sha in snapshot["file_hashes"].items():
        if digest(safe_file(workspace.root, name).read_bytes()) != sha:
            raise RepoCiteError(f"Local file changed since init: {name}")
    facts = verified_facts(workspace)
    known = {fact.fact_id for fact in facts.facts if fact.status == "known"}
    queries = frozen_queries(workspace)
    query_map = {q["query_id"]: q["intent_id"] for q in queries}
    intent_ids = set(query_map.values())
    grouped = defaultdict(list)
    for item in [*proposal.doc_edits, *proposal.metadata_suggestions]:
        if not set(item.fact_ids).issubset(known):
            raise RepoCiteError("All fact_ids must reference verified, known facts")
    for edit in proposal.doc_edits:
        if edit.file not in json.loads(workspace.run["allowed_files_json"]):
            raise RepoCiteError(f"File is outside the edit allowlist: {edit.file}")
        if not set(edit.intent_ids).issubset(intent_ids) or not set(edit.query_ids).issubset(
            query_map
        ):
            raise RepoCiteError("Unknown intent_ids or query_ids")
        if any(query_map[q] not in edit.intent_ids for q in edit.query_ids):
            raise RepoCiteError("query_ids do not belong to the specified intent_ids")
        if edit.old_text == edit.new_text:
            raise RepoCiteError("Replacement must change the document")
        grouped[edit.file].append(edit)
    diff = ""
    expected = {}
    originals = {
        name: safe_file(workspace.root, name).read_bytes().decode("utf-8")
        for name in json.loads(workspace.run["allowed_files_json"])
    }
    replacements = {}
    for name, edits in grouped.items():
        old = originals[name]
        spans = []
        for edit in edits:
            if len(re.findall(r"(?=" + re.escape(edit.old_text) + r")", old)) != 1:
                raise RepoCiteError(f"{name}: old_text must match exactly once")
            if markdown_fences(edit.old_text) != markdown_fences(edit.new_text):
                raise RepoCiteError(
                    f"{name}: replacement introduces an unclosed Markdown code fence"
                )
            start = old.index(edit.old_text)
            spans.append((start, start + len(edit.old_text), edit.new_text))
        spans.sort()
        if any(a[1] > b[0] for a, b in zip(spans, spans[1:], strict=False)):
            raise RepoCiteError(f"{name}: replacement blocks overlap")
        new = old
        for start, end, replacement in reversed(spans):
            new = new[:start] + replacement + new[end:]
        if "\x00" in new or not markdown_fences(new):
            raise RepoCiteError(f"{name}: unclosed Markdown code fence or NUL character")
        replacements[name] = new
        diff += make_diff(name, old, new)
        expected[name] = digest(new)
    validate_documents(workspace.root, originals, replacements)
    if diff:
        checked = subprocess.run(
            ["git", "apply", "--check", "-"],
            input=diff,
            cwd=workspace.root,
            text=True,
            capture_output=True,
            timeout=30,
        )
        if checked.returncode:
            raise RepoCiteError(f"Generated diff is not applicable: {checked.stderr.strip()}")
    destination = workspace.artifact(f"proposals/{proposal.change_id}.json")
    diff_path = destination.with_suffix(".diff")
    with workspace.connection() as conn:
        if conn.execute(
            "SELECT 1 FROM proposals WHERE change_id=?", (proposal.change_id,)
        ).fetchone():
            raise RepoCiteError("change_id already exists; verified proposals are immutable")
        write_json(destination, proposal.model_dump(), exclusive=destination != path.resolve())
        if diff:
            with diff_path.open("x", encoding="utf-8", newline="") as out:
                out.write(diff)
        db.insert(
            conn,
            "proposals",
            {
                "change_id": proposal.change_id,
                "run_id": workspace.run_id,
                "base_commit": proposal.base_commit,
                "proposal_json_path": str(destination),
                "diff_path": str(diff_path) if diff else None,
                "created_at": now(),
            },
        )
        db.state(conn, workspace.run_id, "proposed")
        db.event(
            conn,
            workspace.run_id,
            "proposal",
            "verified",
            {
                "change_id": proposal.change_id,
                "proposal_sha256": digest(destination.read_bytes()),
                "diff_sha256": digest(diff),
                "expected_hashes": expected,
                "hypothesis": proposal.hypothesis,
                "status": proposal.status,
            },
        )
    return {
        "change_id": proposal.change_id,
        "diff": str(diff_path) if diff else None,
        "status": proposal.status,
        "metadata_suggestions": [s.model_dump() for s in proposal.metadata_suggestions],
    }
