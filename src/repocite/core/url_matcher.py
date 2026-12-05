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


DOC_SUFFIXES = (".md", ".markdown", ".mdown", ".rst")
TOPIC_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,49}$")
PACKAGE_REGISTRY_HOSTS = {"pypi.org", "npmjs.com", "crates.io", "pkg.go.dev", "hub.docker.com"}
SKILL_REGISTRY_HOSTS = {"skills.sh", "clawhub.ai", "clawhub.com", "smithery.ai", "glama.ai"}


def surface_kind(url: str) -> str:
    """Classify an external official source URL by ecosystem host."""
    normalized = normalize_url(url)
    if not normalized:
        return "official_docs"
    host = (urlsplit(normalized).hostname or "").lower()
    if host == "pypi.org":
        return "pypi"
    if host == "npmjs.com":
        return "npm"
    if host == "crates.io":
        return "crates"
    if host == "pkg.go.dev":
        return "pkg_go"
    if host == "hub.docker.com":
        return "docker_hub"
    if host.endswith(".github.io"):
        return "github_pages"
    if host in SKILL_REGISTRY_HOSTS:
        return "skill_registry"
    return "official_docs"


def is_repo_doc_path(tail: list[str], netloc: str) -> bool:
    """Return True if a GitHub blob/raw path points to a localized README, SKILL.md, or docs/*.md."""
    if netloc == "github.com" and len(tail) >= 3 and tail[0] in {"blob", "raw"}:
        rel = [p.lower() for p in tail[2:]]
    elif netloc == "raw.githubusercontent.com" and len(tail) >= 2:
        rel = [p.lower() for p in tail[1:]]
    else:
        return False
    if not rel:
        return False
    if len(rel) == 1:
        name = rel[0]
        return name == "skill.md" or (name.startswith("readme.") and name.endswith(DOC_SUFFIXES))
    if rel[0] == "docs" and rel[-1].endswith(DOC_SUFFIXES):
        return True
    if rel[0] == "skills" and rel[-1].endswith(DOC_SUFFIXES):
        return True
    if (
        len(rel) >= 3
        and rel[0] == ".agents"
        and rel[1] == "skills"
        and rel[-1].endswith(DOC_SUFFIXES)
    ):
        return True
    return False


def github_topic_from_url(url: str) -> str | None:
    normalized = normalize_url(url)
    if not normalized:
        return None
    parsed = urlsplit(normalized)
    if parsed.netloc != "github.com":
        return None
    parts = parsed.path.strip("/").split("/")
    if len(parts) == 2 and parts[0].lower() == "topics":
        slug = parts[1].lower()
        return slug if TOPIC_SLUG_RE.fullmatch(slug) else None
    return None


def github_url_pattern(url: str) -> str:
    normalized = normalize_url(url)
    if not normalized:
        return "web"
    if github_topic_from_url(normalized):
        return "topic_page"
    parsed = urlsplit(normalized)
    host = (parsed.hostname or "").lower()
    if host.endswith(".github.io"):
        return "github_pages"
    if host in PACKAGE_REGISTRY_HOSTS:
        return "package_registry"
    if repo_id_from_url(normalized):
        parts = parsed.path.strip("/").split("/")
        tail = parts[2:]
        if not tail:
            return "repo_home"
        if (
            parsed.netloc == "github.com"
            and (
                (
                    len(tail) == 1
                    and tail[0].lower() in {"readme", "readme.md", "readme.rst", "readme.markdown"}
                )
                or (
                    tail[0] in {"blob", "raw"}
                    and len(tail) == 3
                    and tail[-1].lower() in {"readme", "readme.md", "readme.rst", "readme.markdown"}
                )
            )
        ) or (
            parsed.netloc == "raw.githubusercontent.com"
            and len(tail) == 2
            and tail[-1].lower() in {"readme", "readme.md", "readme.rst", "readme.markdown"}
        ):
            return "repo_home"
        if is_repo_doc_path(tail, parsed.netloc):
            return "subpath_doc"
        return "repo_other"
    return "web"


def _matches_declared_prefix(parsed, candidate_url: str) -> bool:
    declared_norm = normalize_url(candidate_url)
    if not declared_norm:
        return False
    declared = urlsplit(declared_norm)
    prefix = declared.path.rstrip("/")
    return parsed.netloc == declared.netloc and (
        parsed.path == prefix or parsed.path.startswith(prefix + "/")
    )


def classify_url(
    url: str,
    target_repo: str,
    docs_url: str | None = None,
    *,
    extra_sources: list[str] | None = None,
) -> Match | None:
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
    if docs_url and _matches_declared_prefix(parsed, docs_url):
        return Match(normalized, repo_id, "official_docs")
    for source_url in extra_sources or []:
        if _matches_declared_prefix(parsed, source_url):
            return Match(normalized, repo_id, "official_source")
    if repo_id == target_repo.lower():
        tail = parts[2:]
        if is_repo_doc_path(tail, parsed.netloc):
            return Match(normalized, repo_id, "repo_doc")
        return Match(normalized, repo_id, "repo_related")
    return Match(normalized, repo_id, "external_repo" if repo_id else "third_party_mention")
