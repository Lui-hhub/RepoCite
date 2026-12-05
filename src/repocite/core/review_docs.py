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
    if proposal.status != "no_actionable_gap":
        for item in proposal.metadata_suggestions:
            if item.field == "description" and len(str(item.value)) > 120:
                warnings.append(
                    f"建议的 GitHub `description` 长度为 {len(str(item.value))} 字符（建议 ≤ 120 字符并前置核心关键词以提升 `<title>` 密度）。"
                )
        if gaps_data:
            observed_topics = [
                t["topic"]
                for t in ((gaps_data.get("hub_opportunities") or {}).get("topic_pages") or [])
                if not t.get("in_repo_topics")
            ]
            proposed_topics = {
                str(t).lower()
                for item in proposal.metadata_suggestions
                if item.field == "topics"
                for t in item.value
            }
            missing_observed = [t for t in observed_topics if t not in proposed_topics]
            if missing_observed:
                warnings.append(
                    "本轮盲测实测命中了 GitHub Topic 聚合页（"
                    + ", ".join(f"`{t}`" for t in missing_observed[:6])
                    + "），但提案 `topics` 尚未包含这些词。"
                )
            source_opps = gaps_data.get("source_opportunities") or []
            has_index_gap = bool((gaps_data.get("funnel") or {}).get("indexation_gap"))
            subpath_winners = any(
                "subpath_doc" in (c.get("url_patterns") or [])
                for c in (gaps_data.get("low_star_competitors") or [])
            )
            has_create_subdoc = any(e.action == "create" for e in proposal.doc_edits)
            if (
                (has_index_gap or source_opps or subpath_winners)
                and not proposal.source_suggestions
                and not proposal.distribution_drafts
                and not has_create_subdoc
            ):
                warnings.append(
                    "当前检测到索引/多信息源机会或低 Star 竞品依赖语义子文档，但提案仅包含常规文本编辑，尚未给出信息源扩展、目录分发或子路径文档建议。"
                )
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

    lines.extend(["## 2.5 多信息源扩展建议（轨道 B）", ""])
    if proposal.source_suggestions:
        for idx, item in enumerate(proposal.source_suggestions, start=1):
            target = f" · `{item.target_url}`" if item.target_url else ""
            lines.append(f"### Source #{idx} · `{item.kind}` — {item.name}{target}")
            lines.append("")
            lines.append(f"- **支撑事实 (`fact_ids`)**: `{', '.join(item.fact_ids)}`")
            lines.append(f"- **理由**: {item.reason}")
            if item.checklist:
                lines.append("- **上线核对清单**:")
                for step in item.checklist:
                    lines.append(f"  - {step}")
            lines.append("")
    else:
        lines.extend(["本提案暂未包含外部信息源扩展建议。", ""])

    lines.extend(["## 2.6 枢纽目录分发草稿（轨道 C · 需人工审阅后自行提交 PR）", ""])
    if proposal.distribution_drafts:
        lines.append("| 目标枢纽仓 | 建议一行介绍草稿 | 支撑事实 | 理由 |")
        lines.append("| --- | --- | --- | --- |")
        for draft in proposal.distribution_drafts:
            lines.append(
                f"| `{_cell(draft.target_repo)}` | {_cell(draft.entry_text)} | "
                f"`{', '.join(draft.fact_ids)}` | {_cell(draft.reason)} |"
            )
        lines.append("")
    else:
        lines.extend(["本提案暂未包含枢纽目录分发草稿。", ""])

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
            repo_url = comp.get("repo_url") or f"https://github.com/{comp['repo_id']}"
            rank = comp.get("best_visible_rank", "?")
            lines.append(f"| [{comp['repo_id']}]({repo_url}) | {star_text} | #{rank} | {cdesc} |")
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
