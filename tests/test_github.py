from types import SimpleNamespace

import httpx

from repocite.core.github import existing_github_token, public_github_client


def test_existing_environment_token_precedes_gh(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "existing-token")
    monkeypatch.setenv("GITHUB_TOKEN", "secondary-token")

    def unexpected(*args, **kwargs):
        raise AssertionError("No gh process needed for an existing environment token")

    monkeypatch.setattr("repocite.core.github.subprocess.run", unexpected)
    assert existing_github_token() == "existing-token"


def test_existing_gh_login_is_reused_without_printing_secret(monkeypatch, capsys):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr("repocite.core.github.shutil.which", lambda _: "/usr/bin/gh")
    calls = []

    def auth_token(command, **kwargs):
        calls.append(command)
        assert kwargs["capture_output"] and kwargs["timeout"] == 5
        return SimpleNamespace(returncode=0, stdout="private-test-token\n")

    monkeypatch.setattr("repocite.core.github.subprocess.run", auth_token)
    assert existing_github_token() == "private-test-token"
    assert calls == [["gh", "auth", "token", "--hostname", "github.com"]]
    assert not capsys.readouterr().out


def test_token_is_limited_to_https_github_api_and_removed_on_redirect(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "private-test-token")
    seen = []

    def transport(request):
        seen.append((str(request.url), request.headers.get("Authorization")))
        if request.url.path == "/redirect":
            return httpx.Response(
                302, headers={"Location": "https://untrusted.invalid/destination"}
            )
        return httpx.Response(200, json={})

    with public_github_client(transport=httpx.MockTransport(transport)) as client:
        client.get("https://api.github.com/repos/owner/repo")
        client.get("https://raw.githubusercontent.com/owner/repo/main/README.md")
        client.get("http://api.github.com/repos/owner/repo")
        client.get("https://api.github.com/redirect")
    assert seen[0][1] == "Bearer private-test-token"
    assert seen[1][1] is None and seen[2][1] is None
    assert seen[-1] == ("https://untrusted.invalid/destination", None)


def test_public_access_without_gh_or_token(monkeypatch):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr("repocite.core.github.find_gh_binary", lambda: None)
    assert existing_github_token() is None


def test_find_gh_binary_fallback_paths(monkeypatch, tmp_path):
    from repocite.core.github import find_gh_binary

    fake_gh = tmp_path / "gh"
    fake_gh.write_text("#!/bin/sh\n")
    fake_gh.chmod(0o755)
    monkeypatch.setattr("repocite.core.github.shutil.which", lambda _: None)
    monkeypatch.setattr("repocite.core.github.GH_FALLBACK_PATHS", (str(fake_gh),))
    assert find_gh_binary() == str(fake_gh)
