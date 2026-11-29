from __future__ import annotations

import argparse
import json
import sqlite3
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
from repocite.core.probe import evaluate
from repocite.core.reporter import gaps, report
from repocite.core.validators import (
    freeze_queries,
    prepare_queries,
    verify_facts,
    verify_proposal,
)
from repocite.core.workspace import Workspace, initialize
from repocite.models import Facts, ManualImport, Proposal, Queries, RunnerConfig, RunnerResult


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
    doctor = command("doctor", run=False, runner=True)
    doctor.add_argument("--local", type=Path, default=Path.cwd())
    for name in ("facts", "queries", "proposal"):
        parent = commands.add_parser(name)
        action = parent.add_subparsers(dest="action", required=True).add_parser(
            "freeze" if name == "queries" else "verify"
        )
        action.add_argument("--run", required=True)
        if name == "queries":
            action.add_argument(
                "--yes",
                "-y",
                action="store_true",
                help="Confirm the displayed list noninteractively",
            )
        if name == "proposal":
            action.add_argument("--file", type=Path, required=True)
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
    measure.add_argument("--export", type=Path)
    importer = command("import-results")
    importer.add_argument("--batch", required=True)
    importer.add_argument("--file", type=Path, required=True)
    gap = command("gaps")
    gap.add_argument("--runner")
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
    skill.add_argument("--force", action="store_true")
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
        )
        return {
            "run_id": workspace.run_id,
            "directory": str(workspace.directory),
            "base_commit": workspace.run["base_commit"],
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
        source = files("repocite").joinpath("skill/SKILL.md").read_text(encoding="utf-8")
        destination = target.resolve() / "SKILL.md"
        if (
            destination.exists()
            and destination.read_text(encoding="utf-8") != source
            and not args.force
        ):
            raise RepoCiteError("Existing skill has local changes; use --force to replace it")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(source, encoding="utf-8")
        return {"installed": str(destination)}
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
        queries, removed = prepare_queries(workspace)
        for query in queries.queries:
            print(
                f"{query.query_id} [{query.intent_id}]{' *' if query.is_representative else ''} {query.query_text}",
                file=sys.stderr,
            )
        print(f"Removed {removed} duplicate queries.", file=sys.stderr)
        if not args.yes and (
            not sys.stdin.isatty() or input("Freeze this exact list? [y/N] ").strip().lower() != "y"
        ):
            raise RepoCiteError(
                "Queries not frozen. Review the list, then confirm with --yes or interactively."
            )
        return freeze_queries(workspace, queries)
    if args.command == "proposal":
        return verify_proposal(workspace, args.file.resolve())
    if args.command == "measure":
        config = load_runner(args.runner, workspace.root, args.config)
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
        return gaps(workspace, args.runner)
    if args.command == "evaluate":
        return evaluate(
            workspace,
            args.runner,
            load_runner(args.runner, workspace.root, args.config),
            commit=args.commit,
            change_id=args.change,
            metadata_updated=args.metadata_updated,
            force_eval=args.force_eval,
            decision=args.decision,
            intents=args.intents,
            recheck=args.recheck,
            export=args.export,
            probe_batch=args.probe_batch,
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
                "runners",
                "publications",
            )
        }
    raise RepoCiteError("Unknown command")


def main(argv: list[str] | None = None) -> int:
    try:
        result = dispatch(parser().parse_args(argv))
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
