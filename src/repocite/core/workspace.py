from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from repocite import db
from repocite.core.common import (
    RepoCiteError,
    digest,
    new_id,
    now,
    read_json,
    safe_file,
    safe_id,
    write_json,
)
from repocite.core.github import find_gh_binary, public_github_client
from repocite.core.url_matcher import normalize_url, repo_id_from_url


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise RepoCiteError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout.strip()


class MetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list) -> None:
        attributes = dict(attrs)
        if tag == "meta" and attributes.get("content"):
            self.meta[attributes.get("property", attributes.get("name", ""))] = attributes[
                "content"
            ]


def github_metadata(repo_id: str) -> dict:
    """Best effort public metadata; missing information stays unknown."""
    errors = []
    payload = None
    method = None
    gh_bin = find_gh_binary()
    if gh_bin:
        try:
            proc = subprocess.run(
                [gh_bin, "api", f"repos/{repo_id}"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0:
                payload = json.loads(proc.stdout)
                method = "gh_api"
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            errors.append(type(exc).__name__)
    with public_github_client(timeout=15) as client:
        if payload is None:
            try:
                response = client.get(
                    f"https://api.github.com/repos/{repo_id}",
                    headers={"Accept": "application/vnd.github+json"},
                )
                response.raise_for_status()
                payload = response.json()
                method = "github_rest"
            except (httpx.HTTPError, ValueError) as exc:
                errors.append(type(exc).__name__)
        if payload is None:
            try:
                response = client.get(f"https://github.com/{repo_id}")
                response.raise_for_status()
                parser = MetaParser()
                parser.feed(response.text)
                payload = {"description": parser.meta.get("og:description")}
                method = "public_meta_tags"
            except httpx.HTTPError as exc:
                errors.append(type(exc).__name__)
    keys = ("description", "topics", "stargazers_count", "created_at", "homepage", "default_branch")
    return {**{k: (payload or {}).get(k) for k in keys}, "method": method, "errors": errors}


@dataclass
class Workspace:
    root: Path
    run: dict

    @property
    def run_id(self) -> str:
        return self.run["run_id"]

    @property
    def home(self) -> Path:
        return self.root / ".repocite"

    @property
    def directory(self) -> Path:
        return self.home / self.run_id

    @property
    def database(self) -> Path:
        return self.home / "repocite.db"

    @property
    def snapshot(self) -> dict:
        path = self.directory / "repo_snapshot.json"
        with self.connection() as conn:
            event = conn.execute(
                "SELECT detail_json FROM audit_events WHERE run_id=? AND stage='init' "
                "AND action='initialized' ORDER BY event_id LIMIT 1",
                (self.run_id,),
            ).fetchone()
        if not event or json.loads(event[0])["snapshot_sha256"] != digest(path.read_bytes()):
            raise RepoCiteError("Repository snapshot differs from the initialization audit record")
        return read_json(path)

    def connection(self):
        return db.connect(self.database)

    def artifact(self, name: str) -> Path:
        return self.directory / name

    def audit(self, stage: str, action: str, detail=None) -> None:
        with self.connection() as conn:
            db.event(conn, self.run_id, stage, action, detail)

    @classmethod
    def load(cls, location: Path, run_id: str) -> Workspace:
        safe_id(run_id)
        location = location.resolve()
        root = next(
            (p for p in [location, *location.parents] if (p / ".repocite/repocite.db").is_file()),
            None,
        )
        if root is None:
            raise RepoCiteError("No .repocite workspace found; run repocite init first")
        with db.connect(root / ".repocite/repocite.db") as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            raise RepoCiteError(f"Unknown run: {run_id}")
        if Path(row["local_path"]).resolve() != root:
            raise RepoCiteError("Workspace was moved; initialize a new run at this location")
        return cls(root, dict(row))


def initialize(
    local: Path,
    repo_url: str,
    files: list[str],
    docs_url: str | None = None,
    *,
    offline: bool = False,
    forbidden_terms: list[str] | None = None,
    project_name_ambiguous: bool = False,
    mode: str = "hitl",
    seed_queries: list[str] | None = None,
    target_language: str = "auto",
    extra_sources: list[str] | None = None,
) -> Workspace:
    if mode not in {"hitl", "fast"}:
        raise RepoCiteError(f"--mode must be 'hitl' or 'fast', got {mode!r}")
    if target_language not in {"auto", "en", "zh", "both"}:
        raise RepoCiteError(
            f"--lang must be 'auto', 'en', 'zh', or 'both', got {target_language!r}"
        )
    cleaned_seeds = list(
        dict.fromkeys(
            cleaned for q in (seed_queries or []) if (cleaned := " ".join(str(q).split()))
        )
    )
    root = local.resolve()
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise RepoCiteError("--local must be the Git repository root")
    try:
        commit = git(root, "rev-parse", "--verify", "HEAD")
    except RepoCiteError as exc:
        raise RepoCiteError(
            "Repository has no commits. Commit its initial documents before init."
        ) from exc
    canonical = normalize_url(repo_url)
    repo_id = repo_id_from_url(repo_url)
    if not repo_id or not canonical or urlsplit(canonical).netloc != "github.com":
        raise RepoCiteError("--repo must be a public GitHub repository URL")
    if len(urlsplit(canonical).path.strip("/").split("/")) != 2:
        raise RepoCiteError("--repo must point to the repository homepage")
    if docs_url and not normalize_url(docs_url):
        raise RepoCiteError("Invalid --docs-url")
    cleaned_sources: list[str] = []
    seen_sources: set[str] = set()
    for src in extra_sources or []:
        norm_src = normalize_url(src)
        if not norm_src:
            raise RepoCiteError(f"Invalid --source-url: {src}")
        if norm_src not in seen_sources:
            seen_sources.add(norm_src)
            cleaned_sources.append(norm_src)
    files = list(dict.fromkeys(files))
    content = {f: safe_file(root, f).read_bytes() for f in files}
    for f in files:
        # A patch must have an unambiguous committed base, including staged changes.
        if git(root, "status", "--porcelain", "--", f):
            raise RepoCiteError(f"Commit or restore {f} before init")
        content[f].decode("utf-8")
    metadata = (
        github_metadata(repo_id) if not offline else {"method": "offline", "available": False}
    )
    try:
        branch = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").removeprefix(
            "origin/"
        )
    except RepoCiteError:
        branch = metadata.get("default_branch") or git(root, "branch", "--show-current") or None
    run_id = new_id("run")
    home = root / ".repocite"
    directory = home / run_id
    directory.mkdir(parents=True)
    for name in ("raw", "proposals", "reports", "snapshots", "batches"):
        (directory / name).mkdir()
    hashes = {}
    for name, data in content.items():
        sha = digest(data)
        hashes[name] = sha
        (directory / "snapshots" / sha).write_bytes(data)
    snapshot = {
        "run_id": run_id,
        "repo_id": repo_id,
        "repo_url": f"https://github.com/{repo_id}",
        "base_commit": commit,
        "default_branch": branch,
        "file_hashes": hashes,
        "github_metadata": metadata,
        "forbidden_terms": forbidden_terms or [],
        "project_name_ambiguous": project_name_ambiguous,
        "mode": mode,
        "target_language": target_language,
        "seed_queries": cleaned_seeds,
        "extra_sources": cleaned_sources,
        "created_at": now(),
    }
    write_json(directory / "repo_snapshot.json", snapshot, exclusive=True)
    db.initialize(home / "repocite.db")
    run = {
        "run_id": run_id,
        "repo_id": repo_id,
        "repo_url": snapshot["repo_url"],
        "local_path": str(root),
        "docs_url": docs_url,
        "allowed_files_json": json.dumps(files),
        "base_commit": commit,
        "status": "initialized",
        "created_at": now(),
        "updated_at": now(),
    }
    with db.connect(home / "repocite.db") as conn:
        db.insert(conn, "runs", run)
        db.event(
            conn,
            run_id,
            "init",
            "initialized",
            {
                "snapshot_sha256": digest(
                    (directory / "repo_snapshot.json").read_bytes(),
                )
            },
        )
    return Workspace(root, run)
