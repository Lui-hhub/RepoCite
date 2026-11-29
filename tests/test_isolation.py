import json
import os
import sys
from pathlib import Path

import pytest

from repocite.core.common import RepoCiteError
from repocite.core.isolation import execute, sanitized_env
from repocite.models import RunnerConfig


def test_environment_cleanup(workspace, monkeypatch):
    monkeypatch.setenv("CUSTOM_PROJECT", str(workspace.root))
    monkeypatch.setenv("GIT_DIR", str(workspace.root / ".git"))
    monkeypatch.setenv("OPENAI_API_KEY", "test-token")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    monkeypatch.setenv("PATH", f"{workspace.root}/bin{os.pathsep}/usr/bin{os.pathsep}.")
    env = sanitized_env(workspace.root, ["CUSTOM_PROJECT", "GIT_DIR", "HOME", "PYTHONPATH"])
    assert env["OPENAI_API_KEY"] == "test-token"
    assert env["HTTPS_PROXY"].endswith(":8080")
    assert env["PATH"] == "/usr/bin"
    assert not {"CUSTOM_PROJECT", "GIT_DIR", "HOME", "PYTHONPATH"} & env.keys()


def test_process_directory_home_and_single_question(workspace, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "empty-home/.codex"))
    code = "import os,json,sys; print(json.dumps({'cwd':os.getcwd(),'pid':os.getpid(),'home':os.environ['HOME'],'files':os.listdir('.'),'prompt':sys.argv[1]}))"
    config = RunnerConfig(command=[sys.executable, "-c", code, "{prompt}"])
    results = [
        json.loads(execute(config, q, workspace.root).stdout)
        for q in ("Question one", "Question two")
    ]
    for result in results:
        assert not Path(result["cwd"]).is_relative_to(workspace.root)
        assert not Path(result["home"]).is_relative_to(workspace.root)
        assert result["files"] == []
        assert "sampleco" not in result["prompt"] and "atlas-kit" not in result["prompt"]
        assert not Path(result["home"]).exists()  # Credentials and runtime are cleaned up.
    assert results[0]["pid"] != results[1]["pid"]
    assert "Question two" not in results[0]["prompt"]


def test_tmpdir_under_repo_is_ignored(workspace, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(workspace.root))
    result = execute(
        RunnerConfig(command=[sys.executable, "-c", "import os; print(os.getcwd())"]),
        "Question",
        workspace.root,
    )
    assert result.status == "ok" and not Path(result.stdout.strip()).is_relative_to(workspace.root)


def test_timeout_and_missing_executable(workspace):
    slow = execute(
        RunnerConfig(
            command=[sys.executable, "-c", "import time; time.sleep(20)"], timeout_seconds=1
        ),
        "q",
        workspace.root,
    )
    assert slow.status == "timeout"
    missing = execute(RunnerConfig(command=["/not/a/runner"]), "q", workspace.root)
    assert missing.status == "failed"


def test_target_path_command_rejected(workspace):
    with pytest.raises(RepoCiteError, match="target repository"):
        execute(
            RunnerConfig(command=[str(workspace.root / "runner.py"), "{query}"]),
            "question",
            workspace.root,
        )


def test_harness_name_is_not_exposed_when_measuring_itself(tmp_path, monkeypatch):
    root = tmp_path / "RepoCite"
    root.mkdir()
    home = tmp_path / "clean-home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    code = "import os,json; print(json.dumps({'cwd':os.getcwd(),'home':os.environ['HOME']}))"
    result = execute(RunnerConfig(command=[sys.executable, "-c", code]), "A neutral question", root)
    assert result.status == "ok"
    context = json.loads(result.stdout)
    assert "repocite" not in context["cwd"].casefold()
    assert "repocite" not in context["home"].casefold()
