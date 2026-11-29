from __future__ import annotations

import os
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from repocite.core.common import RepoCiteError
from repocite.models import RunnerConfig

PRESETS = {
    "codex": {
        "command": [
            "codex",
            "--search",
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--sandbox",
            "read-only",
            "--json",
            "{prompt}",
        ],
        "parser": "codex_jsonl",
    },
    "claude": {
        "command": ["claude", "-p", "{prompt}", "--output-format", "json"],
        "parser": "claude_json",
    },
    "gemini": {
        "command": ["gemini", "-p", "{prompt}", "--output-format", "json"],
        "parser": "gemini_json",
    },
    "manual": {"kind": "manual", "command": []},
}


def load_runner(
    name: str, project: Path | None = None, config_file: Path | None = None
) -> RunnerConfig:
    configs = {key: dict(value) for key, value in PRESETS.items()}
    paths = [
        Path(os.environ.get("REPOCITE_CONFIG_HOME", Path.home() / ".repocite")) / "runners.toml"
    ]
    if project:
        paths.append(project / ".repocite/runners.toml")
    if config_file:
        if not config_file.is_file():
            raise RepoCiteError(f"Runner config not found: {config_file}")
        paths.append(config_file)
    for path in paths:
        if not path.exists():
            continue
        try:
            with path.open("rb") as stream:
                document = tomllib.load(stream)
            for runner_name, overrides in document.get("runners", {}).items():
                configs[runner_name] = {**configs.get(runner_name, {}), **overrides}
        except (OSError, ValueError, TypeError) as exc:
            raise RepoCiteError(f"Invalid runner config {path}: {exc}") from exc
    if name not in configs:
        raise RepoCiteError(f"Unknown runner {name!r}. Define [runners.{name}] in runners.toml.")
    return RunnerConfig.model_validate(configs[name])
