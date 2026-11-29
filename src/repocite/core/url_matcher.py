from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

TRACKING = {"ref", "ref_src", "source", "fbclid", "gclid", "mc_cid", "mc_eid"}
REPO_PATTERN = re.compile(r"^[\w.-]+/[\w.-]+$", re.ASCII)
GITHUB_NAVIGATION = {
    "about",
    "apps",
    "collections",
    "contact",
    "customer-stories",
    "enterprise",
    "events",
    "explore",
    "features",
    "issues",
    "login",
    "marketplace",
    "new",
    "notifications",
    "orgs",
    "pricing",
    "pulls",
    "readme",
    "repositories",
    "resources",
    "search",
    "security",
    "sessions",
    "settings",
    "signup",
    "site",
    "solutions",
    "sponsors",
    "stars",
    "topics",
    "users",
}


def normalize_url(url: str) -> str | None:
    try:
        parsed = urlsplit(url.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        if parsed.username or parsed.password:
            return None
        host = parsed.hostname.lower().removeprefix("www.")
        port = parsed.port
        netloc = host if port in {None, 80, 443} else f"{host}:{port}"
        path = re.sub(r"/{2,}", "/", unquote(parsed.path)).rstrip("/") or "/"
        if ".." in path.split("/") or "\\" in path:
            return None
        query = urlencode(
            [
                (k, v)
                for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                if not k.lower().startswith("utm_") and k.lower() not in TRACKING
            ]
        )
        return urlunsplit(("https", netloc, path, query, ""))
    except (ValueError, TypeError):
        return None


def repo_id_from_url(url: str) -> str | None:
    normalized = normalize_url(url)
    if not normalized:
        return None
    parsed = urlsplit(normalized)
    if parsed.netloc not in {"github.com", "raw.githubusercontent.com"}:
        return None
    parts = parsed.path.strip("/").split("/")
    if len(parts) < 2:
        return None
    if parts[0].lower() in GITHUB_NAVIGATION:
        return None
    repo_id = "/".join(parts[:2]).lower().removesuffix(".git")
    return repo_id if REPO_PATTERN.fullmatch(repo_id) else None


@dataclass(frozen=True)
class Match:
    url: str
    repo_id: str | None
    page_type: str


def classify_url(url: str, target_repo: str, docs_url: str | None = None) -> Match | None:
    normalized = normalize_url(url)
    if not normalized:
        return None
    parsed = urlsplit(normalized)
    repo_id = repo_id_from_url(normalized)
    parts = parsed.path.strip("/").split("/")
    if repo_id == target_repo.lower():
        tail = parts[2:]
        home = not tail and parsed.netloc == "github.com"
        if parsed.netloc == "github.com" and tail:
            home = (
                tail[0].lower() in {"readme", "readme.md", "readme.rst", "readme.markdown"}
                and len(tail) == 1
            ) or (
                tail[0] in {"blob", "raw"}
                and len(tail) == 3
                and tail[-1].lower() in {"readme", "readme.md", "readme.rst", "readme.markdown"}
            )
        if parsed.netloc == "raw.githubusercontent.com":
            home = len(tail) == 2 and tail[-1].lower() in {
                "readme",
                "readme.md",
                "readme.rst",
                "readme.markdown",
            }
        if home:
            return Match(normalized, repo_id, "repo_home")
    docs = normalize_url(docs_url) if docs_url else None
    if docs:
        declared = urlsplit(docs)
        prefix = declared.path.rstrip("/")
        if parsed.netloc == declared.netloc and (
            parsed.path == prefix or parsed.path.startswith(prefix + "/")
        ):
            return Match(normalized, repo_id, "official_docs")
    if repo_id == target_repo.lower():
        return Match(normalized, repo_id, "repo_related")
    return Match(normalized, repo_id, "external_repo" if repo_id else "third_party_mention")
