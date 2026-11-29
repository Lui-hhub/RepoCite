# RepoCite

**English** · [简体中文](README.zh-CN.md)

RepoCite is an **open-source, local CLI and agent-native workspace** for testing whether AI coding agents discover and cite your public GitHub repository, diagnosing README and metadata search gaps, and drafting fact-checked improvements.

It runs isolated blind tests through your logged-in local coding agent (`codex`, `claude`, or `gemini`) with **no extra Search API key**, inspects low-star ranking GitHub peers, and hosts a local review web UI (`http://127.0.0.1:8765/`) so you review and approve every query and edit before anything changes.

## What It Does

- **Isolated AI search visibility & citation blind tests**: Runs each query in a fresh temporary directory outside the target repository using your local coding agent (`codex`, `claude`, `gemini`), or exports per-query manual blind-test packs for web-based AI tools.
- **Goal-first query authoring & lint**: Turns 1–2 plain-language seed queries into natural discovery and comparison queries, then checks for target leaks, README mirroring, constraint stacking, and template monotony before freezing.
- **README search-gap & low-star peer audit**: Extracts the actual search queries agents issue, identifies terms missing from your README and GitHub metadata, and pulls metadata and headings from low-star GitHub repositories that already rank well.
- **Fact-checked proposals & local review studio**: Generates quote-verified unified diffs (supporting both editing existing docs and creating localized docs such as `README.zh-CN.md`) alongside GitHub `description` and `topics` suggestions for inline annotation at `http://127.0.0.1:8765/`.
- **Post-publication evaluation & restrained reports**: Verifies published commits and metadata before re-testing, then outputs static HTML/CSV reports using four fixed verdicts without claiming statistical significance or guaranteed ranking gains.

## Division of Labor (Human + Coding Agent)

- **Human maintainer**: States the goal in chat, reviews and annotates queries/gaps/proposals in the local web UI (`http://127.0.0.1:8765/`), and approves and publishes changes—no need to memorize CLI subcommands.
- **Coding agent**: Runs all `repocite` CLI commands—inspecting source code, verifying facts, linting queries, running isolated blind tests, fetching low-star peers, generating proposals and `.diff` files, and iterating on your annotations. See [SKILL.md](src/repocite/skill/SKILL.md) for the full agent protocol.

## Install

> You do **not** need to `git clone` RepoCite itself to use it. Only the **target repository** you want to measure needs a clean local Git checkout with `.repocite/` added to its `.gitignore`.

**Prerequisites**: Python >= 3.10, `uv`, and at least one logged-in local coding agent (`codex`, `claude`, or `gemini`) with web search enabled (no extra Search API key required).

### Standard Install & Upgrade

```bash
# Install CLI + global agent skill
uv tool install git+https://github.com/Lui-hhub/RepoCite
repocite skill install --global

# Upgrade
uv tool upgrade repocite && repocite skill install --global --force
```

### Local Development Mode (from a RepoCite checkout)

```bash
./install.sh
```

Installs `repocite` in editable mode (`-e`) and symlinks `~/.agents/skills/repocite/SKILL.md` to your local checkout so code and `SKILL.md` changes take effect immediately. Re-run `./install.sh` only when dependencies in `pyproject.toml` change.

### Uninstall

```bash
repocite uninstall
```

Stops any background review server, removes the global skill (`~/.agents/skills/repocite`) and `~/.repocite` config (pass `--keep-config` to keep custom `runners.toml`), and uninstalls the CLI. To clean up local run artifacts from a target repository, run:

```bash
rm -rf /path/to/target-repo/.repocite
```

## Workflow (`hitl` & `fast` Modes)

Open your coding agent inside the **target repository** directory. Two collaboration modes are supported:
- **Human-in-the-Loop (`hitl`, default)**: Anchors queries to your plain-language seed queries and pauses for your review in the browser at both query confirmation and proposal review.
- **Fast mode (`fast`)**: Runs autonomously from fact extraction through baseline measurement, competitor lookup, and proposal generation, then presents the review UI for your final decision.

### 5-Step Collaborator Flow

1. **Start in chat**: Give your agent 1–2 plain-language questions a real user would ask (e.g., *"Use repocite in hitl mode to test this repo. My target question is like 'What tools help make my GitHub repository easier for AI to find?'"*).
2. **Confirm queries**: Open `http://127.0.0.1:8765/`, review query types and lint checks, annotate or request changes, then tell the agent to freeze queries and run the baseline.
3. **Review gaps, low-star peers & proposal**: Refresh `http://127.0.0.1:8765/` to inspect the retrieval funnel, missing search terms, low-star ranking GitHub peers, side-by-side GitHub `description`/`topics` suggestions (with reference `gh repo edit` commands), and highlighted unified diffs. Annotate or reject to iterate.
4. **Approve & publish**: Review the final `.diff`, apply/commit/push to your default branch (`git apply` → `git commit` → `git push`), and update GitHub About `description`/`topics` if accepted.
5. **Re-test after indexing**: Search engines typically need days to weeks to index new repos or major doc updates. Once indexed, run post-publication evaluation and inspect the static HTML/CSV report.

## Local Review Studio Defaults

- **Address & port**: `http://127.0.0.1:8765/` (override with `REPOCITE_REVIEW_PORT` or `--port`).
- **Auto-shutdown TTL**: Exits automatically after **3 hours (`10800s`)** by default (override with `REPOCITE_REVIEW_TTL_SECONDS`; set `0` to disable).
- **Automatic takeover**: Launching `repocite review` for another run or repository cleanly stops the prior RepoCite server on that port and takes over.

## Isolation, Manual Blind Tests & Guardrails

- **Process & directory isolation**: Each blind query runs in a fresh temporary directory outside the target repository with an isolated temporary `HOME` copying only known auth files—excluding global instructions, history, MCP, plugins, and hooks. This prevents accidental context contamination; it is **not** an OS-level sandbox.
- **Manual blind tests (web AI products)**: Export per-query task packs, run each query in its own separate fresh/incognito chat session (never paste the whole pack into one chat), and import the verbatim outputs.
- **Restrained verdicts**: Direction is judged only when complete, web-searched, same-runner before/after runs are comparable. Failures, unsearched calls, `unknown` states, or partial re-checks are always reported as `证据不足或观测未完备`. Reports use four fixed verdicts (`本轮观察到改善` / `结果混合` / `观察到退步` / `证据不足或观测未完备`) and never claim statistical significance or guarantee exposure gains.

## Development & Documentation

```bash
uv sync --locked --dev
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build
```

- Sample inputs: [examples/](examples/)
- Design specification & validation records: [docs/validation.md](docs/validation.md) · [docs/spec.md](docs/spec.md)
- Full coding-agent CLI protocol: [src/repocite/skill/SKILL.md](src/repocite/skill/SKILL.md)
