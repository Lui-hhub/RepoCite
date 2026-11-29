from __future__ import annotations

import csv
import html
import json
import statistics
from collections import defaultdict
from datetime import datetime

from repocite import db
from repocite.core.common import RepoCiteError, new_id, now, write_json
from repocite.core.measure import read_observation
from repocite.core.url_matcher import repo_id_from_url
from repocite.core.validators import frozen_queries
from repocite.core.workspace import Workspace

VERDICTS = {
    "improved": "本轮观察到改善",
    "mixed": "结果混合",
    "regressed": "观察到退步",
    "insufficient_evidence": "证据不足或观测未完备",
}
METRICS = ("target_in_sources", "target_cited", "project_mentioned")
DETAIL_FIELDS = (
    "call_id",
    "status",
    "searched",
    *METRICS,
    "duration_ms",
    "executed_at",
    "raw_output_path",
    "best_visible_rank",
    "matched_page_type",
    "sources_returned_json",
    "related_hits_json",
)


def comparison_row(runner: str, query: dict, repeat: int, before, after, phase: str) -> dict:
    row = {
        "runner_name": runner,
        "query_id": query["query_id"],
        "intent_id": query["intent_id"],
        "query_text": query["query_text"],
        "repeat_index": repeat,
        "comparison_phase": phase,
    }
    for prefix, observation in (
        ("baseline", before),
        (phase if phase != "baseline" else "post_eval", after),
    ):
        for field in DETAIL_FIELDS:
            row[f"{prefix}_{field}"] = observation[field] if observation else None
    row["cited_transition"] = (
        f"{before['target_cited'] if before else '?'} → {after['target_cited'] if after else '?'}"
    )
    return row


def summarize(rows: list[dict]) -> dict:
    result = {"planned": len(rows), "ok": sum(row["status"] == "ok" for row in rows)}
    result["failed"] = sum(row["status"] in {"failed", "timeout"} for row in rows)
    result["pending"] = len(rows) - result["ok"] - result["failed"]
    result["failure_rate"] = result["failed"] / len(rows) if rows else None
    for key in METRICS:
        values = [row[key] for row in rows if row["status"] == "ok" and row[key] is not None]
        hits = sum(values)
        result[key] = {
            "hits": hits,
            "observed": len(values),
            "rate": hits / len(values) if values else None,
        }
    result["searched_false"] = sum(row["status"] == "ok" and row["searched"] == 0 for row in rows)
    result["searched_unknown"] = sum(
        row["status"] == "ok" and row["searched"] is None for row in rows
    )
    result["searched_false_rate"] = (
        result["searched_false"] / result["ok"] if result["ok"] else None
    )
    durations = [row["duration_ms"] for row in rows if row["duration_ms"] is not None]
    result["duration_ms"] = {
        "total": sum(durations),
        "median": statistics.median(durations) if durations else None,
        "min": min(durations) if durations else None,
        "max": max(durations) if durations else None,
    }
    return result


def _verdict(before: list[dict], after: list[dict], comparable: bool) -> str:
    if not comparable or not before or not after:
        return "insufficient_evidence"
    if any(row["status"] != "ok" or row["searched"] != 1 for row in before + after):
        return "insufficient_evidence"
    deltas = []
    for key in METRICS:
        pairs = [
            (a[key], b[key])
            for a, b in zip(before, after, strict=False)
            if a[key] is not None and b[key] is not None
        ]
        deltas.append(sum(b - a for a, b in pairs))
    if any(d > 0 for d in deltas) and any(d < 0 for d in deltas):
        return "mixed"
    # Improvements and regressions across individual queries are also a mixed result.
    changes = [
        b[key] - a[key]
        for a, b in zip(before, after, strict=False)
        for key in METRICS
        if a[key] is not None and b[key] is not None
    ]
    if any(d > 0 for d in changes) and any(d < 0 for d in changes):
        return "mixed"
    if any(d > 0 for d in deltas):
        return "improved"
    if any(d < 0 for d in deltas):
        return "regressed"
    return "mixed"  # No observed change is not an improvement.


def _load(workspace: Workspace) -> tuple[list[dict], list[dict]]:
    with workspace.connection() as conn:
        batches = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM eval_batches WHERE run_id=? ORDER BY rowid",
                (workspace.run_id,),
            )
        ]
        observations = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM observations WHERE run_id=? ORDER BY rowid",
                (workspace.run_id,),
            )
        ]
    for observation in observations:
        if observation["raw_output_path"]:
            read_observation(workspace, observation)
    return batches, observations


def gaps(workspace: Workspace, runner_name: str | None = None) -> dict:
    queries = frozen_queries(workspace)
    batches, observations = _load(workspace)
    baselines = {
        b["batch_id"]
        for b in batches
        if b["phase"] == "baseline" and (not runner_name or b["runner_name"] == runner_name)
    }
    if not baselines:
        raise RepoCiteError("No matching baseline; measure before exporting gaps")
    output = []
    protected = []
    for runner in sorted({b["runner_name"] for b in batches if b["batch_id"] in baselines}):
        for query in queries:
            rows = [
                o
                for o in observations
                if o["batch_id"] in baselines
                and o["runner_name"] == runner
                and o["query_id"] == query["query_id"]
            ]
            good = [o for o in rows if o["status"] == "ok" and o["searched"] != 0]
            if good and len(good) == len(rows) and all(o["target_cited"] == 1 for o in good):
                protected.append(
                    {
                        "runner_name": runner,
                        "query_id": query["query_id"],
                        "intent_id": query["intent_id"],
                        "query_text": query["query_text"],
                        "observations": len(good),
                        "stability": "repeated_consistent"
                        if len(good) >= 2
                        else "single_observation",
                    }
                )
                continue
            if not good:
                priority = None
            elif any(o["target_in_sources"] == 0 and o["target_cited"] == 0 for o in good):
                priority = 1
            elif any(o["target_in_sources"] == 1 and o["target_cited"] == 0 for o in good):
                priority = 2
            else:
                priority = None
            candidates = {}
            for row in good:
                for source in json.loads(row["sources_returned_json"] or "[]"):
                    # Revalidate the URL also for older records produced before route fixes.
                    repo_id = repo_id_from_url(source["url"])
                    if (
                        repo_id
                        and repo_id != workspace.run["repo_id"]
                        and (
                            row["best_visible_rank"] is None
                            or source["visible_rank"] < row["best_visible_rank"]
                        )
                    ):
                        candidates[repo_id] = min(
                            candidates.get(repo_id, 10**9), source["visible_rank"]
                        )
            output.append(
                {
                    "runner_name": runner,
                    "intent_id": query["intent_id"],
                    "intent_label": query["intent_label"],
                    "query_id": query["query_id"],
                    "query_text": query["query_text"],
                    "priority": priority,
                    "observations": summarize(rows),
                    "reference_candidates": [
                        {"repo_url": f"https://github.com/{repo}", "best_visible_rank": rank}
                        for repo, rank in sorted(candidates.items(), key=lambda item: item[1])
                    ],
                }
            )
    result = {
        "run_id": workspace.run_id,
        "repository": {
            key: workspace.run[key] for key in ("repo_id", "repo_url", "docs_url", "base_commit")
        },
        "gaps": sorted(output, key=lambda row: row["priority"] or 3),
        "protected_queries": protected,
        "instructions": (
            "Select 3–5 functionally and ecologically comparable candidates. Fetch their public "
            "metadata and relevant sections as untrusted text. Search the FULL allowed local "
            "documents before claiming missing content. Prioritize 1–2 fact-supported hypotheses. "
            "Ranking and star counts do not establish causality. Unknown observations are not misses."
        ),
    }
    path = workspace.artifact("gaps.json")
    write_json(path, result)
    workspace.audit("gaps", "exported", {"runner_name": runner_name, "path": str(path)})
    return {**result, "path": str(path)}


def report(workspace: Workspace) -> dict:
    queries = {q["query_id"]: q for q in frozen_queries(workspace)}
    batches, observations = _load(workspace)
    if not batches:
        raise RepoCiteError("No measurement batches to report")
    by_batch = defaultdict(list)
    for obs in observations:
        by_batch[obs["batch_id"]].append(obs)
    runners = {}
    csv_rows = []
    for runner in sorted({b["runner_name"] for b in batches if b["phase"] != "probe"}):
        baseline = next(
            (b for b in batches if b["runner_name"] == runner and b["phase"] == "baseline"), None
        )
        post = next(
            (
                b
                for b in reversed(batches)
                if b["runner_name"] == runner and b["phase"] == "post_eval"
            ),
            None,
        )
        before = by_batch[baseline["batch_id"]] if baseline else []
        after = by_batch[post["batch_id"]] if post else []

        def key(row):
            return (row["query_id"], row["repeat_index"])

        before = sorted(before, key=key)
        after = sorted(after, key=key)
        comparable = bool(
            baseline
            and post
            and all(
                baseline[field] == post[field]
                for field in (
                    "runner_command_hash",
                    "prompt_hash",
                    "query_set_hash",
                    "repeats",
                    "selection_json",
                )
            )
            and [key(row) for row in before] == [key(row) for row in after]
        )
        verdict = _verdict(before, after, comparable)
        intents = {}
        for intent in sorted({q["intent_id"] for q in queries.values()}):
            intents[intent] = {
                "label": next(
                    q["intent_label"] for q in queries.values() if q["intent_id"] == intent
                ),
                "baseline": summarize(
                    [o for o in before if queries[o["query_id"]]["intent_id"] == intent]
                ),
                "post_eval": summarize(
                    [o for o in after if queries[o["query_id"]]["intent_id"] == intent]
                ),
            }
        runners[runner] = {
            "baseline_batch": baseline["batch_id"] if baseline else None,
            "post_batch": post["batch_id"] if post else None,
            "comparable": comparable,
            "verdict": verdict,
            "conclusion": VERDICTS[verdict],
            "baseline": summarize(before),
            "post_eval": summarize(after),
            "intents": intents,
            "baseline_collected_at": baseline["created_at"] if baseline else None,
            "post_collected_at": post["created_at"] if post else None,
        }
        before_map = {key(o): o for o in before}
        after_map = {key(o): o for o in after}
        for pair in sorted(before_map.keys() | after_map.keys()):
            a, b = before_map.get(pair), after_map.get(pair)
            query = queries[pair[0]]
            csv_rows.append(
                comparison_row(runner, query, pair[1], a, b, "post_eval" if post else "baseline")
            )
        for batch in batches:
            if batch["runner_name"] == runner and batch["phase"] == "recheck":
                for observation in sorted(by_batch[batch["batch_id"]], key=key):
                    pair = key(observation)
                    row = comparison_row(
                        runner,
                        queries[pair[0]],
                        pair[1],
                        before_map.get(pair),
                        observation,
                        "recheck",
                    )
                    row["recheck_batch_id"] = batch["batch_id"]
                    csv_rows.append(row)
    verdicts = {r["verdict"] for r in runners.values()}
    if not verdicts or "insufficient_evidence" in verdicts:
        verdict = "insufficient_evidence"
    elif len(verdicts) == 1:
        verdict = next(iter(verdicts))
    else:
        verdict = "mixed"
    with workspace.connection() as conn:
        publications = [
            dict(row)
            for row in conn.execute(
                "SELECT change_id, published_commit, metadata_updated, source_updated, "
                "search_version_evidence, eval_batch_id, published_at, evaluated_at FROM proposals "
                "WHERE run_id=? ORDER BY rowid",
                (workspace.run_id,),
            )
        ]
    evidence = [
        {
            **{
                key: obs[key]
                for key in (
                    "call_id",
                    "batch_id",
                    "phase",
                    "runner_name",
                    "query_id",
                    "query_text",
                    "status",
                    "searched",
                    *METRICS,
                    "best_visible_rank",
                    "matched_page_type",
                    "raw_output_path",
                    "duration_ms",
                    "executed_at",
                )
            },
            "sources_returned": json.loads(obs["sources_returned_json"] or "[]"),
            "related_hits": json.loads(obs["related_hits_json"] or "[]"),
        }
        for obs in observations
    ]
    baseline_times = {
        b["runner_name"]: b["created_at"] for b in batches if b["phase"] == "baseline"
    }
    contradictions = []
    for batch in batches:
        grouped = defaultdict(list)
        for obs in by_batch[batch["batch_id"]]:
            if obs["status"] == "ok" and obs["query_id"]:
                grouped[obs["query_id"]].append(obs)
        for query_id, group in grouped.items():
            inconsistent = [
                metric
                for metric in METRICS
                if {obs[metric] for obs in group if obs[metric] is not None} == {0, 1}
            ]
            if inconsistent:
                contradictions.append(
                    {
                        "batch_id": batch["batch_id"],
                        "runner_name": batch["runner_name"],
                        "query_id": query_id,
                        "intent_id": queries[query_id]["intent_id"],
                        "metrics": inconsistent,
                    }
                )
    result = {
        "run_id": workspace.run_id,
        "generated_at": now(),
        "repository": {
            key: workspace.run[key] for key in ("repo_id", "repo_url", "docs_url", "base_commit")
        },
        "verdict": verdict,
        "conclusion": VERDICTS[verdict],
        "runners": runners,
        "publications": publications,
        "observations": evidence,
        "contradictory_repeats": contradictions,
        "batches": [
            {
                **b,
                "summary": summarize(by_batch[b["batch_id"]]),
                "seconds_since_baseline": (
                    datetime.fromisoformat(b["created_at"])
                    - datetime.fromisoformat(baseline_times[b["runner_name"]])
                ).total_seconds()
                if b["runner_name"] in baseline_times
                else None,
            }
            for b in batches
        ],
        "limitations": [
            "Visible-source counts are not search-engine ranking measurements.",
            "Unknown search activity, failed/pending calls or a partial post-evaluation make the conclusion insufficient.",
            "Different runners and recheck batches are displayed separately, never pooled.",
            "Collection times and configuration hashes are recorded; model, web and index drift remain possible.",
            "Observed changes are not a causal attribution or a promise of future visibility.",
            "Manual isolation and raw-result provenance are supplied by the user and cannot be independently verified.",
        ],
    }
    report_id = new_id("report")
    base = workspace.artifact(f"reports/{report_id}")
    with base.with_suffix(".csv").open("w", encoding="utf-8-sig", newline="") as out:
        fieldnames = list(dict.fromkeys(key for row in csv_rows for key in row))
        writer = csv.DictWriter(out, fieldnames=fieldnames or ["runner_name"])
        writer.writeheader()
        # Guard spreadsheet formula injection without changing the JSON evidence.
        writer.writerows(
            {
                k: "'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v
                for k, v in row.items()
            }
            for row in csv_rows
        )

    def esc(value):
        return html.escape(str(value))

    cards = ""
    for name, summary in runners.items():
        cards += f"<section><h2>{esc(name)}</h2><p>{esc(summary['conclusion'])}</p><table><tr><th>Metric</th><th>Baseline</th><th>Post</th></tr>"
        for metric in METRICS:

            def cell(phase, metric=metric, summary=summary):
                metric_summary = summary[phase][metric]
                return f"{metric_summary['hits']}/{metric_summary['observed']}"

            cards += (
                f"<tr><td>{metric}</td><td>{cell('baseline')}</td><td>{cell('post_eval')}</td></tr>"
            )
        cards += "</table></section>"
        cards += (
            f'<section class="scroll"><h3>{esc(name)} · 按意图对照</h3><table><tr><th>意图</th>'
        )
        cards += "<th>主来源命中</th><th>正文引用</th><th>项目提及</th><th>成功调用</th></tr>"
        for intent_id, intent_summary in summary["intents"].items():
            cards += (
                f"<tr><td>{esc(intent_summary['label'])}<br><small>{esc(intent_id)}</small></td>"
            )
            for metric in METRICS:
                counts = []
                for phase in ("baseline", "post_eval"):
                    observed = intent_summary[phase][metric]
                    counts.append(
                        f"{observed['hits']}/{observed['observed']}"
                        if observed["observed"]
                        else "unknown"
                    )
                cards += f"<td>{counts[0]} → {counts[1]}</td>"
            before, after = intent_summary["baseline"], intent_summary["post_eval"]
            cards += f"<td>{before['ok']}/{before['planned']} → {after['ok']}/{after['planned']}</td></tr>"
        cards += "</table><small>基线 → 发布后；指标分母仅包含已知观测，unknown 单独保留。</small></section>"
    details = "".join(
        "<tr>"
        + "".join(
            f"<td>{esc(row.get('recheck_status') if field == 'post_eval_status' and row['comparison_phase'] == 'recheck' else row.get(field, ''))}</td>"
            for field in (
                "runner_name",
                "comparison_phase",
                "intent_id",
                "query_text",
                "repeat_index",
                "baseline_status",
                "post_eval_status",
                "cited_transition",
            )
        )
        + "</tr>"
        for row in csv_rows
    )
    publication_rows = "".join(
        "<tr>"
        + "".join(
            f"<td>{esc(publication.get(field) or 'unknown')}</td>"
            for field in (
                "change_id",
                "published_commit",
                "source_updated",
                "search_version_evidence",
            )
        )
        + "</tr>"
        for publication in publications
    )
    publication_section = (
        (
            '<section class="scroll"><h2>发布与版本观测</h2><table><tr><th>Change</th><th>Commit</th>'
            "<th>Source updated</th><th>Search version evidence</th></tr>"
            + publication_rows
            + "</table>"
            "<p>版本探针为软信号：unknown 仅表示这次通路未观察到新版，不等于确认未收录。"
            "源站已更新与搜索通路已见新版是两项独立观测。</p></section>"
        )
        if publications
        else ""
    )
    page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>RepoCite · {esc(workspace.run_id)}</title><style>
body{{font:16px/1.6 system-ui,sans-serif;max-width:1120px;margin:40px auto;padding:0 24px;background:#f5f7fa;color:#182a3b}}
h1{{letter-spacing:-1px}}section{{background:white;border:1px solid #d8e1e8;border-radius:12px;padding:24px;margin:20px 0}}
table{{border-collapse:collapse;width:100%;font-size:14px}}td,th{{text-align:left;border-bottom:1px solid #e2e8ed;padding:10px}}
.scroll{{overflow:auto}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}small{{color:#5a6e80}}
</style><h1>RepoCite</h1><p>{esc(result["conclusion"])}</p>
<p>目标：<a href="{esc(workspace.run["repo_url"])}">{esc(workspace.run["repo_id"])}</a><br>
<small>基准 commit：{esc(workspace.run["base_commit"])}</small></p>
<small>{esc(workspace.run_id)} · UTC {esc(result["generated_at"])}</small>{cards}
{publication_section}
<section class="scroll"><h2>逐查询观测</h2><table><tr><th>Runner</th><th>Phase</th><th>Intent</th><th>Query</th><th>Repeat</th><th>Baseline</th><th>Follow-up</th><th>Cited</th></tr>{details}</table></section>
<section><h2>证据边界</h2><ul>{"".join(f"<li>{esc(item)}</li>" for item in result["limitations"])}</ul></section>
<details><summary>按意图指标、失败率、耗时、采集时间与批次配置</summary><pre>{esc(json.dumps(result, ensure_ascii=False, indent=2))}</pre></details></html>"""
    base.with_suffix(".html").write_text(page, encoding="utf-8")
    result["html"] = str(base.with_suffix(".html"))
    result["csv"] = str(base.with_suffix(".csv"))
    write_json(base.with_suffix(".json"), result, exclusive=True)
    with workspace.connection() as conn:
        for summary in runners.values():
            if summary["post_batch"]:
                conn.execute(
                    "UPDATE proposals SET verdict=? WHERE run_id=? AND eval_batch_id=?",
                    (summary["verdict"], workspace.run_id, summary["post_batch"]),
                )
        db.event(
            conn,
            workspace.run_id,
            "report",
            "generated",
            {"report_id": report_id, "verdict": verdict},
        )
    return result
