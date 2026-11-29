"""Human-readable Markdown review document generators for proposals."""

from __future__ import annotations

import shlex
from pathlib import Path

from repocite.core.common import read_json
from repocite.core.workspace import Workspace
from repocite.models import Proposal


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


def _gh_edit_command(repo_id: str, suggestions: list) -> str | None:
    if not suggestions:
        return None
    parts = ["gh", "repo", "edit", repo_id]
    for item in suggestions:
        if item.field == "description":
            parts.extend(["--description", str(item.value)])
        elif item.field == "topics":
            for topic in item.value:
                parts.extend(["--add-topic", str(topic)])
    return " ".join(shlex.quote(p) for p in parts)


def render_proposal_review_md(
    workspace: Workspace,
    proposal: Proposal,
    diff: str,
    *,
    gaps_data: dict | None = None,
) -> str:
    """Render a comprehensive Markdown review sheet for human/UI annotation."""
    snapshot = workspace.snapshot
    meta = snapshot.get("github_metadata") or {}
    if gaps_data is None:
        gaps_path = workspace.artifact("gaps.json")
        if gaps_path.is_file():
            gaps_data = read_json(gaps_path)

    lines = [
        f"# 改写提案审阅单 · {proposal.change_id}",
        "",
        f"- **Run ID**: `{workspace.run_id}`",
        f"- **目标仓库**: `{workspace.run['repo_id']}`",
        f"- **状态**: `{proposal.status}`",
        f"- **Base Commit**: `{proposal.base_commit}`",
        f"- **修改假设 (Hypothesis)**: {proposal.hypothesis}",
        "",
    ]

    warnings: list[str] = []
    has_recall_gap = False
    if gaps_data:
        funnel = gaps_data.get("funnel") or {}
        has_recall_gap = funnel.get("recall_gap_count", 0) > 0 or any(
            g.get("priority") == 1 for g in gaps_data.get("gaps", [])
        )
    suggested_fields = {s.field for s in proposal.metadata_suggestions}
    if proposal.status != "no_actionable_gap" and has_recall_gap:
        if not meta.get("description") and "description" not in suggested_fields:
            warnings.append(
                "当前仓库 GitHub `description` 为空且存在召回缺口，但本提案未提供 `description` 建议。"
            )
        if not meta.get("topics") and "topics" not in suggested_fields:
            warnings.append(
                "当前仓库 GitHub `topics` 为空且存在召回缺口，但本提案未提供 `topics` 建议。"
            )
        missing_terms = ((gaps_data or {}).get("lexical_gaps") or {}).get("missing_in_repo") or []
        if any(
            e.gap_type is None or (missing_terms and not e.missing_terms)
            for e in proposal.doc_edits
        ):
            warnings.append(
                "本轮存在召回缺口且检测到检索缺失词，部分 `doc_edits` 未填写 `gap_type` 或 `missing_terms`；"
                "请确认该改写确实命中了核心召回/采纳问题，而非仅仅补充安装说明。"
            )
    if warnings:
        lines.extend(["## 诊断一致性提醒", ""])
        for w in warnings:
            lines.append(f"> **[REVIEW CHECK]** {w}")
        lines.append("")

    lines.extend(["## 1. GitHub 元信息建议（人类视角对照）", ""])
    current_desc = meta.get("description") or "(空)"
    current_topics = ", ".join(meta.get("topics") or []) or "(空)"
    lines.append(f"- **当前远端 Description**: {current_desc}")
    lines.append(f"- **当前远端 Topics**: {current_topics}")
    lines.append("")
    if proposal.metadata_suggestions:
        lines.append("| 字段 | 当前值 | 建议值 | 支撑事实 | 理由 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for item in proposal.metadata_suggestions:
            if item.field == "description":
                cur_val = current_desc
                new_val = str(item.value)
            else:
                cur_val = current_topics
                new_val = ", ".join(str(t) for t in item.value)
            lines.append(
                f"| `{item.field}` | {_cell(cur_val)} | "
                f"{_cell(new_val)} | `{', '.join(item.fact_ids)}` | "
                f"{_cell(item.reason)} |"
            )
        lines.append("")
        cmd = _gh_edit_command(workspace.run["repo_id"], proposal.metadata_suggestions)
        if cmd:
            lines.extend(
                ["**发布时可参考执行（请先核对再运行）：**", "", "```bash", cmd, "```", ""]
            )
    else:
        lines.extend(["本提案未包含 GitHub `description` / `topics` 变更建议。", ""])

    lines.extend(["## 2. 文档修改明细与理由", ""])
    if proposal.doc_edits:
        for idx, edit in enumerate(proposal.doc_edits, start=1):
            lines.append(f"### Edit #{idx} · `{edit.file}` (`{edit.action}`)")
            lines.append("")
            lines.append(f"- **缺口类型 (`gap_type`)**: `{edit.gap_type or '未声明'}`")
            lines.append(f"- **目标意图**: `{', '.join(edit.intent_ids)}`")
            lines.append(f"- **关联查询**: `{', '.join(edit.query_ids)}`")
            lines.append(f"- **事实依据 (`fact_ids`)**: `{', '.join(edit.fact_ids)}`")
            if edit.missing_terms:
                lines.append(f"- **补齐检索词**: `{', '.join(edit.missing_terms)}`")
            if edit.reference_repos:
                lines.append(f"- **参考竞品**: {', '.join(edit.reference_repos)}")
            lines.append(f"- **修改理由**: {edit.reason}")
            if edit.alternatives_rejected:
                lines.append(f"- **放弃的备选方案**: {edit.alternatives_rejected}")
            lines.append("")
    else:
        lines.extend(["本提案不包含文档文本修改。", ""])

    lines.extend(["## 3. Unified Diff 预览", ""])
    if diff.strip():
        lines.extend(["```diff", diff.rstrip("\n"), "```", ""])
    else:
        lines.extend(["(无 Diff)", ""])

    if gaps_data and (gaps_data.get("low_star_competitors") or gaps_data.get("competitors")):
        comps = gaps_data.get("low_star_competitors") or gaps_data.get("competitors")[:5]
        lines.extend(["## 4. 竞品参考摘要", ""])
        lines.append("| 仓库 | Stars | 最佳排名 | Description |")
        lines.append("| --- | ---: | ---: | --- |")
        for comp in comps:
            stars = comp.get("stargazers_count")
            star_text = str(stars) if stars is not None else "?"
            cdesc = (comp.get("description") or "").replace("|", "\\|")[:120]
            lines.append(
                f"| [{comp['repo_id']}]({comp['repo_url']}) | {star_text} | #{comp['best_visible_rank']} | {cdesc} |"
            )
        lines.append("")

    return "\n".join(lines)


def write_proposal_review_md(
    workspace: Workspace,
    proposal: Proposal,
    diff: str,
    *,
    gaps_data: dict | None = None,
) -> Path:
    path = workspace.artifact(f"proposals/{proposal.change_id}.review.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_proposal_review_md(workspace, proposal, diff, gaps_data=gaps_data),
        encoding="utf-8",
    )
    return path
