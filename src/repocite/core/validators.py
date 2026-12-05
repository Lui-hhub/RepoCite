from __future__ import annotations

import difflib
import json
import re
import subprocess
from collections import defaultdict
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
from repocite.core.query_engine import (
    freeze_queries as freeze_queries,
)
from repocite.core.query_engine import (
    frozen_queries as frozen_queries,
)
from repocite.core.query_engine import (
    prepare_queries as prepare_queries,
)
from repocite.core.query_engine import (
    query_leaks as query_leaks,
)
from repocite.core.query_engine import (
    unique as unique,
)
from repocite.core.query_engine import (
    whitespace as whitespace,
)
from repocite.core.review_docs import write_proposal_review_md
from repocite.core.workspace import Workspace, git
from repocite.models import Facts, Proposal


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


ALLOWED_NEW_DOC_SUFFIXES = {".md", ".markdown", ".mdown", ".rst", ".txt"}


def _safe_new_doc_path(root: Path, relative: str) -> Path:
    if any(c in relative for c in "\n\r\t\x00"):
        raise RepoCiteError("File names containing control characters are unsupported")
    path = Path(relative)
    if path.is_absolute() or any(p in {"..", ".git", ".repocite", ".github"} for p in path.parts):
        raise RepoCiteError(f"New document path is not allowed: {relative}")
    if path.suffix.lower() not in ALLOWED_NEW_DOC_SUFFIXES:
        raise RepoCiteError(
            f"Only documentation files ({', '.join(sorted(ALLOWED_NEW_DOC_SUFFIXES))}) "
            f"can be created: {relative}"
        )
    root_resolved = root.resolve()
    resolved = (root_resolved / path).resolve()
    if not resolved.is_relative_to(root_resolved):
        raise RepoCiteError(f"New document escapes repository: {relative}")
    if resolved.exists() or resolved.is_symlink():
        raise RepoCiteError(
            f"File already exists ({relative}); declare it in --files at init and use action='edit'"
        )
    cur = root_resolved
    for part in path.parts[:-1]:
        cur = cur / part
        if cur.is_symlink() and not cur.resolve().is_relative_to(root_resolved):
            raise RepoCiteError(f"Symlink parent escapes repository: {relative}")
    return resolved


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


def make_create_diff(name: str, new: str) -> str:
    raw_lines = new.splitlines(keepends=True)
    body = "".join(
        "+" + (line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
        for line in raw_lines
    )
    return (
        f"diff --git a/{name} b/{name}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{name}\n"
        f"@@ -0,0 +1,{len(raw_lines)} @@\n"
        f"{body}"
    )


def verify_proposal(workspace: Workspace, path: Path) -> dict:
    proposal = Proposal.model_validate(read_json(path))
    safe_id(proposal.change_id)
    if proposal.base_commit != workspace.run["base_commit"]:
        raise RepoCiteError("Proposal base_commit does not match the run snapshot")
    verified_head = git(workspace.root, "rev-parse", "HEAD")
    head_advanced = verified_head != proposal.base_commit
    snapshot = workspace.snapshot
    for name, sha in snapshot["file_hashes"].items():
        if digest(safe_file(workspace.root, name).read_bytes()) != sha:
            raise RepoCiteError(f"Local file changed since init: {name}")
    facts = verified_facts(workspace)
    known = {fact.fact_id for fact in facts.facts if fact.status == "known"}
    queries = frozen_queries(workspace)
    query_map = {q["query_id"]: q["intent_id"] for q in queries}
    intent_ids = set(query_map.values())
    allowed_files = set(json.loads(workspace.run["allowed_files_json"]))
    grouped_edits = defaultdict(list)
    creates = {}
    for item in [
        *proposal.doc_edits,
        *proposal.metadata_suggestions,
        *proposal.source_suggestions,
        *proposal.distribution_drafts,
    ]:
        if not set(item.fact_ids).issubset(known):
            raise RepoCiteError("All fact_ids must reference verified, known facts")
    for edit in proposal.doc_edits:
        if not set(edit.intent_ids).issubset(intent_ids) or not set(edit.query_ids).issubset(
            query_map
        ):
            raise RepoCiteError("Unknown intent_ids or query_ids")
        if any(query_map[q] not in edit.intent_ids for q in edit.query_ids):
            raise RepoCiteError("query_ids do not belong to the specified intent_ids")
        if edit.action == "create":
            _safe_new_doc_path(workspace.root, edit.file)
            if edit.file in creates or edit.file in grouped_edits:
                raise RepoCiteError(f"{edit.file}: cannot combine or repeat create actions")
            creates[edit.file] = edit
            continue
        if edit.file not in allowed_files:
            raise RepoCiteError(f"File is outside the edit allowlist: {edit.file}")
        if edit.file in creates:
            raise RepoCiteError(f"{edit.file}: cannot combine edit and create on the same file")
        if edit.old_text == edit.new_text:
            raise RepoCiteError("Replacement must change the document")
        grouped_edits[edit.file].append(edit)
    diff = ""
    expected = {}
    originals = {
        name: safe_file(workspace.root, name).read_bytes().decode("utf-8")
        for name in json.loads(workspace.run["allowed_files_json"])
    }
    replacements = {}
    for name, edits in grouped_edits.items():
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
    for name, edit in creates.items():
        new = edit.new_text
        if "\x00" in new or not markdown_fences(new):
            raise RepoCiteError(f"{name}: unclosed Markdown code fence or NUL character")
        replacements[name] = new
        diff += make_create_diff(name, new)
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
            "SELECT 1 FROM proposals WHERE run_id=? AND change_id=?",
            (workspace.run_id, proposal.change_id),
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
                "verified_head": verified_head,
                "head_advanced": head_advanced,
            },
        )
    review_path = write_proposal_review_md(workspace, proposal, diff)
    return {
        "change_id": proposal.change_id,
        "diff": str(diff_path) if diff else None,
        "review_md": str(review_path),
        "status": proposal.status,
        "verified_head": verified_head,
        "head_advanced": head_advanced,
        "metadata_suggestions": [s.model_dump() for s in proposal.metadata_suggestions],
        "source_suggestions": [s.model_dump() for s in proposal.source_suggestions],
        "distribution_drafts": [d.model_dump() for d in proposal.distribution_drafts],
    }
