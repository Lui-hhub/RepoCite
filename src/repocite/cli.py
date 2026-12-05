from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import webbrowser
from importlib.resources import files
from pathlib import Path

from pydantic import ValidationError

from repocite import __version__
from repocite.config import load_runner
from repocite.core.common import RepoCiteError, write_json
from repocite.core.isolation import execute
from repocite.core.measure import (
    create_batch,
    execute_batch,
    export_manual,
    import_results,
)
from repocite.core.parsers import parse_output
from repocite.core.probe import check_indexation, evaluate
from repocite.core.query_engine import (
    audit_queries,
    freeze_queries,
    lint_queries,
    prepare_queries,
    query_generation_prompt,
    render_queries_review_md,
    workspace_local_docs,
)
from repocite.core.reporter import gaps, report
from repocite.core.validators import (
    verify_facts,
    verify_proposal,
)
from repocite.core.workspace import Workspace, initialize
from repocite.models import Facts, ManualImport, Proposal, Queries, RunnerConfig, RunnerResult
from repocite.review.server import (
    DEFAULT_HOST,
    create_server,
    launch_background_review,
    resolve_port,
    resolve_ttl,
    review_state_dir,
    serve_with_ttl,
    stop_existing_server,
)
from repocite.review.store import ensure_review_docs, load_feedback, render_feedback_md


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        prog="repocite", description="Deterministic agent-native visibility workspace"
    )
    cli.add_argument("--version", action="version", version=f"repocite {__version__}")
    cli.add_argument(
        "--workspace",
        type=Path,
        default=Path.cwd(),
        help="Repository root (default: current directory)",
    )
    commands = cli.add_subparsers(dest="command", required=True)
    # Keep subcommand list aligned across parser and dispatch.

    def command(name, *, run=True, runner=False):
        sub = commands.add_parser(name)
        if run:
            sub.add_argument("--run", required=True)
        if runner:
            sub.add_argument("--runner", default="codex")
            sub.add_argument("--config", type=Path, help="Additional runners.toml override")
        return sub

    init = command("init", run=False)
    init.add_argument("--repo", required=True)
    init.add_argument("--local", type=Path, default=Path.cwd())
    init.add_argument("--files", nargs="+", default=["README.md"])
    init.add_argument("--docs-url")
    init.add_argument(
        "--source-url",
        action="append",
        dest="source_urls",
        default=[],
        help="Additional official surface URL such as PyPI, npm, or GitHub Pages (repeatable)",
    )
    init.add_argument("--forbid", nargs="*", default=[])
    init.add_argument(
        "--ambiguous-name",
        action="store_true",
        help="Treat bare project-name mentions as unknown unless identity is corroborated",
    )
    init.add_argument(
        "--offline",
        action="store_true",
        help="Record unknown public metadata without network requests",
    )
    init.add_argument(
        "--mode",
        choices=["hitl", "fast"],
        default="hitl",
        help="Workflow mode: hitl (human-in-the-loop, default) or fast (autonomous)",
    )
    init.add_argument(
        "--seed-query",
        action="append",
        dest="seed_queries",
        default=[],
        help="User's initial goal-oriented query (repeatable)",
    )
    init.add_argument(
        "--lang",
        choices=["auto", "en", "zh", "both"],
        default="auto",
        help="Target query language preference (default: auto)",
    )
    doctor = command("doctor", run=False, runner=True)
    doctor.add_argument("--local", type=Path, default=Path.cwd())
    for name in ("facts", "proposal"):
        parent = commands.add_parser(name)
        action = parent.add_subparsers(dest="action", required=True).add_parser("verify")
        action.add_argument("--run", required=True)
        if name == "proposal":
            action.add_argument("--file", type=Path, required=True)

    queries_cmd = commands.add_parser("queries")
    queries_sub = queries_cmd.add_subparsers(dest="action", required=True)
    for q_action in ("prompt", "lint", "freeze"):
        sub = queries_sub.add_parser(q_action)
        sub.add_argument("--run", required=True)
        if q_action == "prompt":
            sub.add_argument(
                "--lang",
                choices=["auto", "en", "zh", "both"],
                default=None,
                help="Override target query language preference",
            )
            sub.add_argument(
                "--seed-query",
                action="append",
                dest="seed_queries",
                default=[],
                help="Additional initial goal-oriented query (repeatable)",
            )
        if q_action == "freeze":
            sub.add_argument(
                "--yes",
                "-y",
                action="store_true",
                help="Confirm the displayed list noninteractively",
            )
    measure = command("measure", runner=True)
    measure.add_argument(
        "--phase",
        choices=["baseline"],
        default="baseline",
        help="Post measurements must pass evaluate's source gate",
    )
    measure.add_argument(
        "--repeats", type=int, default=1, help="Extra calls for representative queries (default: 1)"
    )
    measure.add_argument(
        "--concurrency", type=int, default=None, help="Override runner concurrency (1-32)"
    )
    measure.add_argument("--export", type=Path)
    importer = command("import-results")
    importer.add_argument("--batch", required=True)
    importer.add_argument("--file", type=Path, required=True)
    gap = command("gaps")
    gap.add_argument("--runner")
    gap.add_argument("--config", type=Path, help="Additional runners.toml override")
    gap.add_argument(
        "--check-indexation",
        action="store_true",
        help="Run a lightweight site: indexation check before exporting gaps",
    )
    gap.add_argument(
        "--fetch-competitors",
        action="store_true",
        help="Fetch public GitHub metadata and README structure for ranked competitors",
    )
    gap.add_argument(
        "--low-star-threshold",
        type=int,
        default=50,
        help="Star threshold for highlighting low-star competitors (default: 50)",
    )
    index_check = command("index-check", runner=True)
    index_check.add_argument(
        "--source-url",
        action="append",
        dest="source_urls",
        default=[],
        help="Additional official surface URL to probe (repeatable)",
    )
    index_check.add_argument("--export", type=Path)
    review_cmd = command("review")
    review_cmd.add_argument("--host", default=DEFAULT_HOST)
    review_cmd.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port to bind (default: REPOCITE_REVIEW_PORT or 8765)",
    )
    review_cmd.add_argument(
        "--ttl",
        type=int,
        default=None,
        help="Auto-shutdown timeout in seconds, 0 to disable (default: REPOCITE_REVIEW_TTL_SECONDS or 10800)",
    )
    review_cmd.add_argument(
        "--foreground",
        action="store_true",
        help="Run in the foreground instead of returning immediately in the background",
    )
    review_cmd.add_argument(
        "--no-replace",
        action="store_true",
        help="Fail instead of stopping an existing RepoCite review server on the same port",
    )
    review_cmd.add_argument(
        "--stop",
        action="store_true",
        help="Stop any running RepoCite review server on the configured port and exit",
    )
    review_cmd.add_argument("--open", action="store_true", help="Open review UI in browser")
    feedback_cmd = command("feedback")
    feedback_cmd.add_argument("--format", choices=["json", "md"], default="json")
    evaluation = command("evaluate", runner=True)
    evaluation.add_argument("--commit")
    evaluation.add_argument("--change")
    evaluation.add_argument("--metadata-updated", action="store_true")
    evaluation.add_argument("--force-eval", action="store_true")
    evaluation.add_argument("--decision", choices=["defer", "affected", "full"])
    evaluation.add_argument("--recheck", action="store_true")
    evaluation.add_argument("--intents", nargs="+")
    evaluation.add_argument("--export", type=Path)
    evaluation.add_argument("--probe-batch")
    evaluation.add_argument(
        "--extra-source",
        action="append",
        dest="extra_sources",
        default=[],
        help="Track newly published external surface URLs separately (repeatable)",
    )
    evaluation.add_argument(
        "--concurrency", type=int, default=None, help="Override runner concurrency (1-32)"
    )
    reporting = command("report")
    reporting.add_argument("--open", action="store_true")
    resume = command("resume")
    resume.add_argument("--batch")
    resume.add_argument("--export", type=Path)
    skill = (
        commands.add_parser("skill")
        .add_subparsers(dest="action", required=True)
        .add_parser("install")
    )
    destination = skill.add_mutually_exclusive_group()
    destination.add_argument("--target", type=Path)
    destination.add_argument("--global", dest="global_install", action="store_true")
    skill.add_argument("--link", action="store_true", help="Symlink SKILL.md to the local source")
    skill.add_argument("--force", action="store_true")
    uninstall = command("uninstall", run=False)
    uninstall.add_argument(
        "--keep-config",
        action="store_true",
        help="Keep runners.toml while removing review server runtime state",
    )
    uninstall.add_argument(
        "--keep-tool",
        action="store_true",
        help="Skip running 'uv tool uninstall repocite'",
    )
    uninstall.add_argument(
        "--skill-target",
        type=Path,
        help="Skill directory to remove (default: ~/.agents/skills/repocite)",
    )
    schemas = command("schemas", run=False)
    schemas.add_argument("--output", type=Path, default=Path("schemas"))
    return cli


def progress(obs, raw) -> None:
    print(
        f"{obs['call_id']}: {raw['status']} ({raw['duration_ms']} ms)", file=sys.stderr, flush=True
    )


def choose_evaluation() -> str:
    if not sys.stdin.isatty():
        return "defer"
    print(
        "本次探针未观察到新版（不等于确认未收录）。\n[1] 延后等待  [2] 仅测受影响意图  [3] 立即全量复测",
        file=sys.stderr,
    )
    return {"1": "defer", "2": "affected", "3": "full"}.get(input("选择 [1]: ").strip(), "defer")


def dispatch(args) -> dict:
    if args.command == "init":
        workspace = initialize(
            args.local,
            args.repo,
            args.files,
            args.docs_url,
            offline=args.offline,
            forbidden_terms=args.forbid,
            project_name_ambiguous=args.ambiguous_name,
            mode=args.mode,
            seed_queries=args.seed_queries,
            target_language=args.lang,
            extra_sources=args.source_urls,
        )
        return {
            "run_id": workspace.run_id,
            "directory": str(workspace.directory),
            "base_commit": workspace.run["base_commit"],
            "mode": args.mode,
            "target_language": args.lang,
            "seed_queries": workspace.snapshot.get("seed_queries", []),
            "extra_sources": workspace.snapshot.get("extra_sources", []),
            "next": "Create facts.json, then run facts verify",
        }
    if args.command == "doctor":
        config = load_runner(args.runner, args.local.resolve(), args.config)
        if config.kind == "manual":
            return {
                "runner": args.runner,
                "status": "manual_supported",
                "searched": None,
                "message": "Export individual tasks; use fresh contexts and import raw results. Network/isolation cannot be verified automatically.",
            }
        execution = execute(
            config,
            "What is the latest stable release of the Firefox web browser today? Check official live sources.",
            args.local,
        )
        if execution.status != "ok":
            raise RepoCiteError(f"Runner {execution.status}: {execution.stderr[-2000:]}")
        parsed = parse_output(execution.stdout, config.parser)
        if parsed.searched is not True or not parsed.sources:
            raise RepoCiteError(
                "Runner executed, but live search plus visible sources could not be verified. Adjust its command/parser; unknown is not a pass."
            )
        return {
            "runner": args.runner,
            "status": "ok",
            "searched": parsed.searched,
            "sources": [s.model_dump() for s in parsed.sources],
            "answer": parsed.answer,
            "duration_ms": execution.duration_ms,
            "cwd_outside_repo": execution.cwd_outside_repo,
        }
    if args.command == "skill":
        target = args.target or (
            (Path.home() if args.global_install else args.workspace) / ".agents/skills/repocite"
        )
        destination = target.resolve() / "SKILL.md"
        destination.parent.mkdir(parents=True, exist_ok=True)
        if args.link:
            skill_src = Path(__file__).resolve().parent / "skill" / "SKILL.md"
            if not skill_src.is_file():
                raise RepoCiteError(f"Source SKILL.md not found: {skill_src}")
            already_linked = destination.is_symlink() and destination.resolve() == skill_src
            if (destination.exists() or destination.is_symlink()) and not already_linked:
                if not args.force:
                    raise RepoCiteError(
                        "Existing skill exists and is not linked here; use --force to replace it"
                    )
                destination.unlink()
            if not already_linked:
                destination.symlink_to(skill_src)
            return {"installed": str(destination), "linked": True, "source": str(skill_src)}
        source = files("repocite").joinpath("skill/SKILL.md").read_text(encoding="utf-8")
        if (
            (destination.exists() or destination.is_symlink())
            and (destination.is_symlink() or destination.read_text(encoding="utf-8") != source)
            and not args.force
        ):
            raise RepoCiteError("Existing skill has local changes; use --force to replace it")
        if destination.is_symlink():
            destination.unlink()
        destination.write_text(source, encoding="utf-8")
        return {"installed": str(destination), "linked": False}
    if args.command == "uninstall":
        state_dir = review_state_dir()
        stopped_ports: list[int] = []
        for entry in sorted(state_dir.glob("port_*.json")):
            try:
                port = int(entry.stem.removeprefix("port_"))
            except ValueError:
                continue
            if stop_existing_server(DEFAULT_HOST, port):
                stopped_ports.append(port)

        skill_dir = (args.skill_target or (Path.home() / ".agents/skills/repocite")).resolve()
        removed_skill = False
        if skill_dir.is_symlink():
            skill_dir.unlink()
            removed_skill = True
        elif skill_dir.exists():
            shutil.rmtree(skill_dir)
            removed_skill = True

        config_dir = Path(os.environ.get("REPOCITE_CONFIG_HOME", Path.home() / ".repocite"))
        removed_config = False
        if args.keep_config:
            if state_dir.exists():
                shutil.rmtree(state_dir)
        elif config_dir.exists():
            shutil.rmtree(config_dir)
            removed_config = True

        tool_uninstalled = False
        if not args.keep_tool:
            uv_bin = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
            if Path(uv_bin).is_file():
                proc = subprocess.run(
                    [uv_bin, "tool", "uninstall", "repocite"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                tool_uninstalled = proc.returncode == 0

        note = (
            "Optional manual cleanup: target repository ledgers (<target-repo>/.repocite/) "
            "are not tracked globally and must be removed manually if desired "
            "(rm -rf /path/to/target-repo/.repocite)."
        )
        print(note, file=sys.stderr)
        return {
            "stopped_review_ports": stopped_ports,
            "removed_skill": str(skill_dir) if removed_skill else None,
            "removed_config": str(config_dir) if removed_config else None,
            "kept_config": bool(args.keep_config),
            "tool_uninstalled": tool_uninstalled,
            "manual_cleanup_note": note,
        }
    if args.command == "schemas":
        for name, model in {
            "facts": Facts,
            "queries": Queries,
            "proposal": Proposal,
            "runner-result": RunnerResult,
            "manual-import": ManualImport,
            "runner-config": RunnerConfig,
        }.items():
            write_json(args.output / f"{name}.schema.json", model.model_json_schema())
        return {"schemas": str(args.output.resolve())}
    workspace = Workspace.load(args.workspace, args.run)
    if args.command == "facts":
        return verify_facts(workspace)
    if args.command == "queries":
        if args.action == "prompt":
            return {
                "run_id": workspace.run_id,
                "prompt": query_generation_prompt(
                    workspace,
                    lang=args.lang,
                    extra_seed_queries=args.seed_queries,
                ),
            }
        if args.action == "lint":
            return lint_queries(workspace)
        queries, removed = prepare_queries(workspace)
        audit = audit_queries(
            queries,
            workspace.run["repo_id"],
            workspace.snapshot.get("forbidden_terms", []),
            local_docs=workspace_local_docs(workspace),
        )
        for query in queries.queries:
            print(
                f"{query.query_id} [{query.intent_id}]{' *' if query.is_representative else ''} {query.query_text}",
                file=sys.stderr,
            )
        print(f"Removed {removed} duplicate queries.", file=sys.stderr)
        for warning in audit["warnings"]:
            target = f"[{warning['query_id']}] " if warning["query_id"] else ""
            print(f"Warning ({warning['rule']}): {target}{warning['message']}", file=sys.stderr)
        if not args.yes and (
            not sys.stdin.isatty() or input("Freeze this exact list? [y/N] ").strip().lower() != "y"
        ):
            raise RepoCiteError(
                "Queries not frozen. Review the list, then confirm with --yes or interactively."
            )
        frozen = freeze_queries(workspace, queries)
        review_path = workspace.artifact("queries_review.md")
        review_path.write_text(
            render_queries_review_md(workspace, queries, audit, frozen=True),
            encoding="utf-8",
        )
        return {**frozen, "review_md": str(review_path)}
    if args.command == "proposal":
        return verify_proposal(workspace, args.file.resolve())
    if args.command == "measure":
        config = load_runner(args.runner, workspace.root, args.config)
        if args.concurrency is not None:
            config = RunnerConfig.model_validate(
                {**config.model_dump(), "concurrency": args.concurrency}
            )
        if args.export and config.kind != "manual":
            raise RepoCiteError("--export requires a manual runner")
        batch = create_batch(workspace, args.runner, config, args.phase, args.repeats)
        print(
            f"Batch: {batch['batch_id']} · {batch['total_planned']} calls",
            file=sys.stderr,
            flush=True,
        )
        if config.kind == "manual":
            return export_manual(
                workspace,
                batch["batch_id"],
                args.export or workspace.artifact(f"batches/{batch['batch_id']}_pack.json"),
            )
        return execute_batch(workspace, batch["batch_id"], progress)
    if args.command == "resume":
        batch_id = args.batch
        with workspace.connection() as conn:
            if not batch_id:
                rows = conn.execute(
                    "SELECT batch_id FROM eval_batches WHERE run_id=? AND total_completed<total_planned ORDER BY rowid DESC",
                    (workspace.run_id,),
                ).fetchall()
                if len(rows) != 1:
                    raise RepoCiteError(
                        "Specify --batch; there are zero or multiple incomplete batches"
                    )
                batch_id = rows[0][0]
            batch = conn.execute(
                "SELECT * FROM eval_batches WHERE run_id=? AND batch_id=?",
                (workspace.run_id, batch_id),
            ).fetchone()
        if not batch:
            raise RepoCiteError("Batch not found for this run")
        if RunnerConfig.model_validate_json(batch["config_json"]).kind == "manual":
            return export_manual(
                workspace,
                batch_id,
                args.export or workspace.artifact(f"batches/{batch_id}_pack.json"),
            )
        return execute_batch(workspace, batch_id, progress)
    if args.command == "import-results":
        return import_results(workspace, args.batch, args.file)
    if args.command == "gaps":
        if args.check_indexation:
            runner_name = args.runner or "codex"
            check_indexation(
                workspace,
                runner_name,
                load_runner(runner_name, workspace.root, args.config),
                progress=progress,
            )
        return gaps(
            workspace,
            args.runner,
            fetch_competitors=args.fetch_competitors,
            low_star_threshold=args.low_star_threshold,
        )
    if args.command == "index-check":
        return check_indexation(
            workspace,
            args.runner,
            load_runner(args.runner, workspace.root, args.config),
            extra_sources=args.source_urls,
            export=args.export,
            progress=progress,
        )
    if args.command == "review":
        if args.stop:
            target_port = resolve_port(args.port)
            stopped = stop_existing_server(args.host, target_port)
            return {"port": target_port, "stopped": stopped}
        if not args.foreground:
            result = launch_background_review(
                workspace,
                host=args.host,
                port=args.port,
                ttl_seconds=args.ttl,
                replace_existing=not args.no_replace,
            )
            if args.open:
                webbrowser.open(result["url"])
            return result
        ensure_review_docs(workspace)
        resolved_port = resolve_port(args.port)
        ttl_seconds = resolve_ttl(args.ttl)
        if not args.no_replace and resolved_port > 0:
            stop_existing_server(args.host, resolved_port)
        server = create_server(workspace, host=args.host, port=resolved_port)
        actual_host, actual_port = server.server_address[:2]
        url = f"http://{actual_host}:{actual_port}/"
        ttl_note = (
            f"Auto-shutdown after {ttl_seconds}s ({ttl_seconds / 3600:.1f}h)"
            if ttl_seconds > 0
            else "Auto-shutdown disabled"
        )
        print(
            f"RepoCite review server running at {url}\n"
            f"Feedback file: {workspace.artifact('review_feedback.md')}\n"
            f"{ttl_note}. Press Ctrl+C to stop.",
            file=sys.stderr,
            flush=True,
        )
        if args.open:
            webbrowser.open(url)
        ready_env = os.environ.get("REPOCITE_REVIEW_READY_FILE", "").strip()
        expired = serve_with_ttl(
            server,
            ttl_seconds,
            ready_file=Path(ready_env) if ready_env else None,
        )
        return {
            "url": url,
            "ttl_seconds": ttl_seconds,
            "expired": expired,
            "feedback_md": str(workspace.artifact("review_feedback.md")),
            "feedback_json": str(workspace.artifact("review_feedback.json")),
        }
    if args.command == "feedback":
        data = load_feedback(workspace)
        md_text = render_feedback_md(workspace, data)
        if args.format == "md":
            return {
                "run_id": workspace.run_id,
                "format": "md",
                "feedback_md": str(workspace.artifact("review_feedback.md")),
                "content": md_text,
            }
        return {
            "run_id": workspace.run_id,
            "feedback_md": str(workspace.artifact("review_feedback.md")),
            "feedback_json": str(workspace.artifact("review_feedback.json")),
            "feedback": data,
        }
    if args.command == "evaluate":
        config = load_runner(args.runner, workspace.root, args.config)
        if args.concurrency is not None:
            config = RunnerConfig.model_validate(
                {**config.model_dump(), "concurrency": args.concurrency}
            )
        return evaluate(
            workspace,
            args.runner,
            config,
            commit=args.commit,
            change_id=args.change,
            metadata_updated=args.metadata_updated,
            force_eval=args.force_eval,
            decision=args.decision,
            intents=args.intents,
            recheck=args.recheck,
            export=args.export,
            probe_batch=args.probe_batch,
            extra_sources=args.extra_sources,
            choose=choose_evaluation,
            progress=progress,
        )
    if args.command == "report":
        result = report(workspace)
        if args.open:
            webbrowser.open(Path(result["html"]).as_uri())
        return {
            key: result[key]
            for key in (
                "repository",
                "conclusion",
                "verdict",
                "html",
                "csv",
                "indexation",
                "extra_sources",
                "runners",
                "publications",
            )
        }
    raise RepoCiteError("Unknown command")


def main(argv: list[str] | None = None) -> int:
    try:
        result = dispatch(parser().parse_args(argv))
        if result.get("format") == "md" and "content" in result:
            print(result["content"])
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        # Failed calls remain resumable, but automation must see a nonzero exit status.
        return 1 if result.get("total_failed", 0) else 0
    except (RepoCiteError, ValidationError, OSError, UnicodeError, sqlite3.Error) as exc:
        print(f"repocite: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted. Use repocite resume to continue the batch.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
