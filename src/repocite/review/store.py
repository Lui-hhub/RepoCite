"""Structured review feedback persistence and Markdown export for RepoCite."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from repocite.core.common import RepoCiteError, new_id, now, read_json, safe_id, write_json
from repocite.core.gaps import (
    _extract_terms,
    _load_baseline_data,
    _observation_search_queries,
    _repo_corpus,
    render_gaps_review_md,
)
from repocite.core.query_engine import audit_queries, render_queries_review_md
from repocite.core.review_docs import render_proposal_review_md
from repocite.core.workspace import Workspace
from repocite.models import Proposal, Queries, RunnerConfig

DecisionType = Literal["pending", "approved", "changes_requested", "rejected"]
TagType = Literal["fix", "reject", "metadata", "competitor", "question", "keep"]

VALID_DECISIONS = {"pending", "approved", "changes_requested", "rejected"}
VALID_TAGS = {"fix", "reject", "metadata", "competitor", "question", "keep"}


def _enrich_gaps_if_needed(workspace: Workspace, gaps_data: dict) -> dict:
    """Enrich legacy gaps.json in memory without mutating audited files or DB."""
    if "funnel" in gaps_data and "lexical_gaps" in gaps_data:
        return gaps_data
    batches, observations, raw_cache = _load_baseline_data(workspace)
    batch_parsers = {
        b["batch_id"]: RunnerConfig.model_validate_json(b["config_json"]).parser for b in batches
    }
    baselines = {b["batch_id"] for b in batches if b["phase"] == "baseline"}
    all_issued: list[str] = []
    enriched_gaps = []
    recall_count = 0
    citation_count = 0
    unverified_count = 0
    for item in gaps_data.get("gaps", []):
        priority = item.get("priority")
        if priority == 1:
            gtype = "recall_gap"
            recall_count += 1
        elif priority == 2:
            gtype = "citation_gap"
            citation_count += 1
        else:
            gtype = "unverified"
            unverified_count += 1
        rows = [
            o
            for o in observations
            if o["batch_id"] in baselines
            and o["runner_name"] == item.get("runner_name")
            and o["query_id"] == item.get("query_id")
            and o["status"] == "ok"
            and o["searched"] != 0
        ]
        issued = []
        seen = set()
        for row in rows:
            for sq in _observation_search_queries(row, raw_cache, batch_parsers):
                if sq not in seen:
                    seen.add(sq)
                    issued.append(sq)
                    all_issued.append(sq)
        enriched_gaps.append(
            {
                **item,
                "gap_type": item.get("gap_type") or gtype,
                "issued_search_queries": item.get("issued_search_queries") or issued,
            }
        )
    corpus = _repo_corpus(workspace)
    term_counts = _extract_terms(all_issued)
    missing_terms = []
    present_terms = []
    for term, count in term_counts.most_common(40):
        entry = {"term": term, "count": count}
        if (
            re.search(rf"(?<!\w){re.escape(term)}(?!\w)", corpus)
            if term.isascii()
            else term in corpus
        ):
            present_terms.append(entry)
        else:
            missing_terms.append(entry)
    competitors_path = workspace.artifact("competitors.json")
    competitors = (
        read_json(competitors_path).get("competitors", []) if competitors_path.is_file() else []
    )
    threshold = gaps_data.get("low_star_threshold", 50)
    low_star = [
        c
        for c in competitors
        if c.get("stargazers_count") is not None and c["stargazers_count"] <= threshold
    ]
    protected = gaps_data.get("protected_queries", [])
    return {
        **gaps_data,
        "funnel": {
            "total_query_slots": len(enriched_gaps) + len(protected),
            "protected_count": len(protected),
            "recall_gap_count": recall_count,
            "citation_gap_count": citation_count,
            "unverified_count": unverified_count,
        },
        "lexical_gaps": {
            "total_issued_searches": len(all_issued),
            "missing_in_repo": missing_terms,
            "present_in_repo": present_terms,
        },
        "low_star_threshold": threshold,
        "competitors": competitors,
        "low_star_competitors": low_star,
        "gaps": enriched_gaps,
    }


def _proposal_records(workspace: Workspace) -> list[dict]:
    with workspace.connection() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT change_id, proposal_json_path, diff_path, created_at FROM proposals "
                "WHERE run_id=? ORDER BY rowid",
                (workspace.run_id,),
            )
        ]


def get_gaps_snapshot(workspace: Workspace) -> dict | None:
    gaps_path = workspace.artifact("gaps.json")
    if not gaps_path.is_file():
        return None
    return _enrich_gaps_if_needed(workspace, read_json(gaps_path))


def ensure_review_docs(workspace: Workspace) -> list[dict]:
    """Discover reviewable documents and lazily generate missing *.review.md sheets."""
    docs: list[dict] = []
    snapshot = workspace.snapshot

    frozen_q = workspace.artifact("queries_frozen.json")
    draft_q = workspace.artifact("queries.json")
    q_review = workspace.artifact("queries_review.md")
    if frozen_q.is_file() or draft_q.is_file():
        if not q_review.is_file():
            q_source = frozen_q if frozen_q.is_file() else draft_q
            queries = Queries.model_validate(read_json(q_source))
            audit = audit_queries(
                queries,
                workspace.run["repo_id"],
                snapshot.get("forbidden_terms", []),
            )
            q_review.write_text(
                render_queries_review_md(workspace, queries, audit, frozen=frozen_q.is_file()),
                encoding="utf-8",
            )
        docs.append(
            {
                "doc_key": "queries",
                "title": "查询集审阅 (Queries)",
                "kind": "queries",
                "path": str(q_review),
            }
        )

    gaps_data = get_gaps_snapshot(workspace)
    g_review = workspace.artifact("gaps_review.md")
    if gaps_data is not None:
        if not g_review.is_file():
            g_review.write_text(render_gaps_review_md(gaps_data, snapshot), encoding="utf-8")
        docs.append(
            {
                "doc_key": "gaps",
                "title": "缺口与低 Star 竞品 (Gaps)",
                "kind": "gaps",
                "path": str(g_review),
            }
        )

    for rec in _proposal_records(workspace):
        change_id = safe_id(rec["change_id"])
        p_review = workspace.artifact(f"proposals/{change_id}.review.md")
        if not p_review.is_file():
            proposal = Proposal.model_validate(read_json(Path(rec["proposal_json_path"])))
            diff = (
                Path(rec["diff_path"]).read_text(encoding="utf-8")
                if rec.get("diff_path") and Path(rec["diff_path"]).is_file()
                else ""
            )
            p_review.write_text(
                render_proposal_review_md(workspace, proposal, diff, gaps_data=gaps_data),
                encoding="utf-8",
            )
        docs.append(
            {
                "doc_key": f"proposal:{change_id}",
                "title": f"提案审阅 ({change_id})",
                "kind": "proposal",
                "change_id": change_id,
                "path": str(p_review),
            }
        )

    return docs


def resolve_doc_path(workspace: Workspace, doc_key: str) -> tuple[dict, Path]:
    docs = ensure_review_docs(workspace)
    for item in docs:
        if item["doc_key"] == doc_key:
            return item, Path(item["path"])
    raise RepoCiteError(f"Unknown review document key: {doc_key}")


def load_feedback(workspace: Workspace) -> dict:
    path = workspace.artifact("review_feedback.json")
    if not path.is_file():
        return {
            "run_id": workspace.run_id,
            "repo_id": workspace.run["repo_id"],
            "updated_at": None,
            "documents": {},
            "annotations": [],
        }
    return read_json(path)


def render_feedback_md(workspace: Workspace, data: dict) -> str:
    lines = [
        f"# 人工审阅批注与修改意见 · {workspace.run_id}",
        "",
        f"- **目标仓库**: `{workspace.run['repo_id']}`",
        f"- **更新时间**: {data.get('updated_at') or '(暂无记录)'}",
        "",
    ]
    documents = data.get("documents") or {}
    annotations = data.get("annotations") or []
    if not documents and not annotations:
        lines.append("当前暂无人工批注或打回意见。")
        lines.append("")
        return "\n".join(lines)

    all_keys = list(
        dict.fromkeys([*documents.keys(), *(a["doc_key"] for a in annotations if a.get("doc_key"))])
    )
    for doc_key in all_keys:
        doc_state = documents.get(doc_key) or {}
        decision = doc_state.get("decision", "pending")
        summary = doc_state.get("summary", "")
        doc_anns = [a for a in annotations if a.get("doc_key") == doc_key]
        lines.append(f"## 文档 `{doc_key}` · 结论: `{decision}`")
        lines.append("")
        if summary:
            lines.append(f"- **总体意见**: {summary}")
            lines.append("")
        if doc_anns:
            lines.append("### 逐条批注")
            lines.append("")
            for idx, ann in enumerate(doc_anns, start=1):
                loc = ""
                if ann.get("line_start"):
                    loc = (
                        f" (L{ann['line_start']}-L{ann['line_end']})"
                        if ann.get("line_end") and ann["line_end"] != ann["line_start"]
                        else f" (L{ann['line_start']})"
                    )
                sec = f" · `{ann['section']}`" if ann.get("section") else ""
                lines.append(f"#### {idx}. [{ann.get('tag', 'fix')}]{loc}{sec} · `{ann['id']}`")
                lines.append("")
                if ann.get("quote"):
                    for qline in str(ann["quote"]).splitlines():
                        lines.append(f"> {qline}")
                    lines.append("")
                lines.append(f"**修改/审阅意见**: {ann['comment']}")
                lines.append("")
        elif not summary:
            lines.append("(无逐条批注)")
            lines.append("")

    lines.extend(
        [
            "---",
            "给 Coding Agent 的提示：请逐条处理上述标注和 `changes_requested` / `rejected` 文档；"
            "修改完成后重新运行相应的校验命令（如 `queries lint` 或生成新 `change_id` 运行 `proposal verify`）。",
            "",
        ]
    )
    return "\n".join(lines)


def save_feedback(workspace: Workspace, data: dict) -> dict:
    payload = {
        "run_id": workspace.run_id,
        "repo_id": workspace.run["repo_id"],
        "updated_at": now(),
        "documents": data.get("documents", {}),
        "annotations": data.get("annotations", []),
    }
    write_json(workspace.artifact("review_feedback.json"), payload)
    md_path = workspace.artifact("review_feedback.md")
    md_path.write_text(render_feedback_md(workspace, payload), encoding="utf-8")
    return {
        **payload,
        "feedback_json": str(workspace.artifact("review_feedback.json")),
        "feedback_md": str(md_path),
    }


def add_annotation(
    workspace: Workspace,
    *,
    doc_key: str,
    quote: str,
    comment: str,
    tag: str = "fix",
    section: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
) -> tuple[dict, dict]:
    resolve_doc_path(workspace, doc_key)
    comment_clean = str(comment).strip()
    if not comment_clean:
        raise RepoCiteError("Annotation comment cannot be empty")
    if tag not in VALID_TAGS:
        raise RepoCiteError(f"Invalid annotation tag: {tag}")
    data = load_feedback(workspace)
    item = {
        "id": new_id("ann"),
        "doc_key": doc_key,
        "quote": str(quote).strip(),
        "section": str(section).strip() if section else None,
        "line_start": int(line_start) if line_start is not None else None,
        "line_end": int(line_end) if line_end is not None else None,
        "tag": tag,
        "comment": comment_clean,
        "created_at": now(),
    }
    data.setdefault("annotations", []).append(item)
    saved = save_feedback(workspace, data)
    return item, saved


def delete_annotation(workspace: Workspace, annotation_id: str) -> dict:
    safe_id(annotation_id)
    data = load_feedback(workspace)
    before = len(data.get("annotations", []))
    data["annotations"] = [a for a in data.get("annotations", []) if a.get("id") != annotation_id]
    if len(data["annotations"]) == before:
        raise RepoCiteError(f"Annotation not found: {annotation_id}")
    return save_feedback(workspace, data)


def set_decision(
    workspace: Workspace,
    *,
    doc_key: str,
    decision: str,
    summary: str = "",
) -> dict:
    resolve_doc_path(workspace, doc_key)
    if decision not in VALID_DECISIONS:
        raise RepoCiteError(f"Invalid decision: {decision}")
    data = load_feedback(workspace)
    data.setdefault("documents", {})[doc_key] = {
        "decision": decision,
        "summary": str(summary).strip(),
        "updated_at": now(),
    }
    return save_feedback(workspace, data)


def get_review_state(workspace: Workspace) -> dict:
    docs = ensure_review_docs(workspace)
    feedback = load_feedback(workspace)
    doc_states = feedback.get("documents", {})
    anns = feedback.get("annotations", [])
    for doc in docs:
        key = doc["doc_key"]
        state = doc_states.get(key) or {}
        doc["decision"] = state.get("decision", "pending")
        doc["summary"] = state.get("summary", "")
        doc["annotation_count"] = sum(1 for a in anns if a.get("doc_key") == key)
    gaps_data = get_gaps_snapshot(workspace)
    snapshot = workspace.snapshot
    return {
        "run_id": workspace.run_id,
        "repo_id": workspace.run["repo_id"],
        "repo_url": workspace.run["repo_url"],
        "base_commit": workspace.run["base_commit"],
        "github_metadata": snapshot.get("github_metadata") or {},
        "docs": docs,
        "gaps_summary": (
            {
                "funnel": gaps_data.get("funnel"),
                "lexical_gaps": gaps_data.get("lexical_gaps"),
                "low_star_threshold": gaps_data.get("low_star_threshold", 50),
                "competitors": gaps_data.get("competitors", []),
                "low_star_competitors": gaps_data.get("low_star_competitors", []),
            }
            if gaps_data
            else None
        ),
        "feedback": feedback,
        "feedback_md_path": str(workspace.artifact("review_feedback.md")),
        "feedback_json_path": str(workspace.artifact("review_feedback.json")),
    }
