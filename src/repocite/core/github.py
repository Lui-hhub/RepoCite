"""Optional existing GitHub credentials for public source verification."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import httpx

GH_FALLBACK_PATHS = (
    "/snap/bin/gh",
    "/opt/homebrew/bin/gh",
    "/usr/local/bin/gh",
)


def find_gh_binary() -> str | None:
    """Locate the GitHub CLI binary across PATH and common package-manager paths."""
    if shutil.which("gh"):
        return "gh"
    candidates = [*GH_FALLBACK_PATHS, str(Path.home() / ".local/bin/gh")]
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def existing_github_token() -> str | None:
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(name, "").strip()
        if token:
            return token
    gh_bin = find_gh_binary()
    if gh_bin:
        try:
            result = subprocess.run(
                [gh_bin, "auth", "token", "--hostname", "github.com"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                return result.stdout.strip() or None
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


class GitHubAPIAuth(httpx.Auth):
    def __init__(self, token: str | None):
        self.token = token

    def auth_flow(self, request: httpx.Request):
        # Never attach GitHub credentials to raw content or any other host.
        if self.token and request.url.scheme == "https" and request.url.host == "api.github.com":
            request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


def public_github_client(*, timeout: int = 20, transport=None) -> httpx.Client:
    return httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": "RepoCite/0.1"},
        auth=GitHubAPIAuth(existing_github_token()),
        transport=transport,
    )
