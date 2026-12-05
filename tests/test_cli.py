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


def test_skill_install_link(tmp_path, capsys):
    target = tmp_path / "linked_skill"
    assert main(["skill", "install", "--target", str(target), "--link"]) == 0
    out = json.loads(capsys.readouterr().out)
    installed = target / "SKILL.md"
    assert out["linked"] is True
    assert installed.is_symlink()
    assert "Never simulate a blind test" in installed.read_text()
    # Re-running --link when already pointing to the same source succeeds idempotently.
    assert main(["skill", "install", "--target", str(target), "--link"]) == 0
    capsys.readouterr()


def test_uninstall_cleans_skill_config_and_servers(frozen, tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "runners.toml").write_text("[runners.custom]\nkind='manual'\n")
    monkeypatch.setenv("REPOCITE_CONFIG_HOME", str(cfg))

    skill_dir = tmp_path / "skill_dir"
    assert main(["skill", "install", "--target", str(skill_dir), "--link"]) == 0
    capsys.readouterr()

    from repocite.review.server import launch_background_review

    launched = launch_background_review(frozen, host="127.0.0.1", port=0, ttl_seconds=60)
    port = launched["port"]

    assert (
        main(
            [
                "uninstall",
                "--keep-config",
                "--keep-tool",
                "--skill-target",
                str(skill_dir),
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert port in out["stopped_review_ports"]
    assert not skill_dir.exists()
    assert (cfg / "runners.toml").is_file()
    assert not (cfg / "review_servers").exists()
    assert "rm -rf /path/to/target-repo/.repocite" in out["manual_cleanup_note"]

    assert main(["uninstall", "--keep-tool", "--skill-target", str(skill_dir)]) == 0
    capsys.readouterr()
    assert not cfg.exists()


def test_cli_init_source_url_and_index_check(workspace, tmp_path, capsys):
    assert (
        main(
            [
                "init",
                "--local",
                str(workspace.root),
                "--repo",
                "https://github.com/sampleco/atlas-kit",
                "--offline",
                "--source-url",
                "https://pypi.org/project/atlas-kit/",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["extra_sources"] == ["https://pypi.org/project/atlas-kit"]
    assert (
        main(
            [
                "--workspace",
                str(workspace.root),
                "index-check",
                "--run",
                out["run_id"],
                "--runner",
                "manual",
                "--export",
                str(tmp_path / "idx.json"),
            ]
        )
        == 0
    )
    idx_out = json.loads(capsys.readouterr().out)
    assert (tmp_path / "idx.json").is_file() and idx_out["batch_id"].startswith("batch_")
