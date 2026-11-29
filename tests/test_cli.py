import json
import subprocess
import sys

from repocite.cli import main
from repocite.config import load_runner
from repocite.core.common import write_json
from repocite.core.workspace import Workspace


def test_help_and_version_subprocess():
    proc = subprocess.run(
        [sys.executable, "-m", "repocite.cli", "--version"], capture_output=True, text=True
    )
    assert proc.returncode == 0 and "0.1.0" in proc.stdout


def test_skill_and_schemas(tmp_path, capsys):
    assert main(["skill", "install", "--target", str(tmp_path / "skill")]) == 0
    assert "Never simulate a blind test" in (tmp_path / "skill/SKILL.md").read_text()
    assert main(["schemas", "--output", str(tmp_path / "schemas")]) == 0
    assert len(list((tmp_path / "schemas").glob("*.json"))) == 6
    capsys.readouterr()


def test_manual_doctor(capsys):
    assert main(["doctor", "--runner", "manual"]) == 0
    assert json.loads(capsys.readouterr().out)["searched"] is None


def test_cli_offline_init_and_missing_run(workspace, capsys):
    assert (
        main(
            [
                "init",
                "--local",
                str(workspace.root),
                "--repo",
                "https://github.com/sampleco/atlas-kit",
                "--offline",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert Workspace.load(workspace.root, result["run_id"]).run["status"] == "initialized"
    assert main(["--workspace", str(workspace.root), "report", "--run", "missing"]) == 2


def test_config_precedence(tmp_path, monkeypatch):
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setenv("REPOCITE_CONFIG_HOME", str(home))
    (home / "runners.toml").write_text("[runners.codex]\ntimeout_seconds=77\n")
    project = tmp_path / "project"
    (project / ".repocite").mkdir(parents=True)
    (project / ".repocite/runners.toml").write_text("[runners.codex]\nconcurrency=1\n")
    config = load_runner("codex", project)
    assert config.timeout_seconds == 77 and config.concurrency == 1


def test_bad_query_is_blocked_without_traceback(workspace, capsys):
    args = ["--workspace", str(workspace.root)]
    assert main([*args, "facts", "verify", "--run", workspace.run_id]) == 0
    write_json(
        workspace.artifact("queries.json"),
        {
            "queries": [
                {
                    "query_id": "q",
                    "intent_id": "i",
                    "intent_label": "x",
                    "query_text": "Use Atlas-Kit",
                    "is_representative": True,
                }
            ]
        },
    )
    assert main([*args, "queries", "freeze", "--run", workspace.run_id, "--yes"]) == 2
    output = capsys.readouterr()
    assert "leaks" in output.err and "Traceback" not in output.err
