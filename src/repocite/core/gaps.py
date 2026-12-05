"""Baseline gap diagnosis, search-query lexical comparison, and competitor profiling."""

from __future__ import annotations

import json
import re
from collections import Counter
from urllib.parse import quote, urlsplit

import httpx

from repocite import db
from repocite.core.common import now, read_json, safe_file, write_json
from repocite.core.github import public_github_client
from repocite.core.measure import read_observation
from repocite.core.parsers import extract_search_queries
from repocite.core.query_engine import frozen_queries
from repocite.core.url_matcher import (
    github_topic_from_url,
    github_url_pattern,
    normalize_url,
    repo_id_from_url,
    surface_kind,
)
from repocite.core.workspace import Workspace
from repocite.models import RunnerConfig

HUB_REPO_NAME_RE = re.compile(
    r"(?:^|[-_.])(awesome|skills?|agentskills?|directory|catalog|curated|lists?)(?:$|[-_.])",
    re.IGNORECASE,
)

STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "cli",
    "for",
    "from",
    "github",
    "how",
    "in",
    "is",
    "it",
    "no",
    "of",
    "on",
    "or",
    "repo",
    "that",
    "the",
    "this",
    "to",
    "tool",
    "tools",
    "use",
    "using",
    "what",
    "which",
    "with",
    "without",
}


def _load_baseline_data(workspace: Workspace) -> tuple[list[dict], list[dict], dict[str, dict]]:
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
    raw_cache: dict[str, dict] = {}
    for observation in observations:
        if observation["raw_output_path"]:
            raw_cache[observation["call_id"]] = read_observation(workspace, observation)
    return batches, observations, raw_cache


def _observation_search_queries(
    obs: dict, raw_cache: dict[str, dict], batch_parsers: dict[str, str]
) -> list[str]:
    raw = raw_cache.get(obs["call_id"])
    if not raw:
        return []
    parsed = raw.get("parsed_result") or {}
    existing = parsed.get("search_queries") or []
    if existing:
        return [str(q) for q in existing if str(q).strip()]
    parser_name = batch_parsers.get(obs["batch_id"], "")
    stdout = raw.get("stdout", "")
    if stdout and parser_name:
        return extract_search_queries(stdout, parser_name)
    return []


def _extract_terms(search_queries: list[str]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for query in search_queries:
        cleaned = re.sub(r"https?://\S+|site:\S+", " ", query)
        for quoted in re.findall(r'"([^"]{2,60})"', cleaned):
            term = " ".join(quoted.split()).strip().lower()
            if term and term not in STOPWORDS:
                counts[term] += 1
        without_quotes = re.sub(r'"[^"]*"', " ", cleaned)
        for token in re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}|[\u4e00-\u9fff]{2,8}", without_quotes):
            low = token.lower()
            if low in STOPWORDS or low.startswith("-"):
                continue
            counts[low] += 1
    return counts


def _repo_corpus(workspace: Workspace) -> str:
    parts: list[str] = []
    for name in json.loads(workspace.run["allowed_files_json"]):
        try:
            parts.append(safe_file(workspace.root, name).read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            continue
    meta = workspace.snapshot.get("github_metadata") or {}
    if meta.get("description"):
        parts.append(str(meta["description"]))
    if meta.get("topics"):
        parts.append(" ".join(str(t) for t in meta["topics"]))
    return "\n".join(parts).lower()


def _summarize_obs(rows: list[dict]) -> dict:
    ok = sum(r["status"] == "ok" for r in rows)
    failed = sum(r["status"] in {"failed", "timeout"} for r in rows)
    result = {
        "planned": len(rows),
        "ok": ok,
        "failed": failed,
        "pending": len(rows) - ok - failed,
    }
    for metric in ("target_in_sources", "target_cited", "project_mentioned"):
        vals = [r[metric] for r in rows if r["status"] == "ok" and r[metric] is not None]
        result[metric] = {
            "hits": sum(vals),
            "observed": len(vals),
            "rate": (sum(vals) / len(vals)) if vals else None,
        }
    return result


def fetch_competitor_metadata(
    candidates: list[dict],
    *,
    limit: int = 8,
    client: httpx.Client | None = None,
) -> list[dict]:
    """Fetch public GitHub metadata and README head snippets for ranked candidates."""
    own_client = client is None
    client = client or public_github_client(timeout=15)
    records: list[dict] = []
    try:
        for item in candidates[:limit]:
            repo_id = item["repo_id"]
            entry = {
                "repo_id": repo_id,
                "repo_url": f"https://github.com/{repo_id}",
                "best_visible_rank": item["best_visible_rank"],
                "hit_count": item["hit_count"],
                "matched_urls": list(item.get("matched_urls") or [])[:5],
                "url_patterns": sorted(item.get("url_patterns") or []),
                "available": False,
                "stargazers_count": None,
                "description": None,
                "description_length": 0,
                "topics": [],
                "homepage": None,
                "created_at": None,
                "language": None,
                "headings": [],
                "readme_excerpt": None,
                "error": None,
            }
            try:
                resp = client.get(f"https://api.github.com/repos/{repo_id}")
                resp.raise_for_status()
                meta = resp.json()
                branch = meta.get("default_branch") or "main"
                desc = meta.get("description")
                entry.update(
                    {
                        "available": True,
                        "stargazers_count": meta.get("stargazers_count"),
                        "description": desc,
                        "description_length": len(desc) if desc else 0,
                        "topics": meta.get("topics") or [],
                        "homepage": meta.get("homepage") or None,
                        "created_at": meta.get("created_at"),
                        "language": meta.get("language"),
                    }
                )
                for candidate_name in ("README.md", "readme.md"):
                    raw_resp = client.get(
                        f"https://raw.githubusercontent.com/{repo_id}/{quote(branch, safe='')}/{candidate_name}"
                    )
                    if raw_resp.status_code == 200:
                        lines = raw_resp.text.splitlines()
                        entry["headings"] = [
                            line.strip()
                            for line in lines[:120]
                            if re.match(r"^#{1,3}\s+", line.strip())
                        ][:8]
                        excerpt = [line.strip() for line in lines[:25] if line.strip()][:8]
                        entry["readme_excerpt"] = "\n".join(excerpt)
                        break
            except (httpx.HTTPError, ValueError) as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"
            records.append(entry)
    finally:
        if own_client:
            client.close()
    return records


def _detect_hub_opportunities(
    observations: list[dict],
    target_repo: str,
    current_topics: list[str],
) -> dict:
    topic_stats: dict[str, dict] = {}
    hub_stats: dict[str, dict] = {}
    domain_counts: Counter[str] = Counter()
    existing_topics = {str(t).lower() for t in current_topics}
    target_lower = target_repo.lower()

    for obs in observations:
        for source in json.loads(obs.get("sources_returned_json") or "[]"):
            url = source.get("url") or ""
            rank = source.get("visible_rank") or 10**9
            norm = normalize_url(url)
            if not norm:
                continue
            topic = github_topic_from_url(norm)
            if topic:
                stat = topic_stats.setdefault(
                    topic,
                    {
                        "topic": topic,
                        "url": f"https://github.com/topics/{topic}",
                        "hit_count": 0,
                        "best_visible_rank": rank,
                        "in_repo_topics": topic in existing_topics,
                    },
                )
                stat["hit_count"] += 1
                stat["best_visible_rank"] = min(stat["best_visible_rank"], rank)
                continue
            repo_id = repo_id_from_url(norm)
            if repo_id and repo_id != target_lower:
                repo_name = repo_id.split("/", 1)[1]
                if HUB_REPO_NAME_RE.search(repo_name):
                    stat = hub_stats.setdefault(
                        repo_id,
                        {
                            "repo_id": repo_id,
                            "repo_url": f"https://github.com/{repo_id}",
                            "hit_count": 0,
                            "best_visible_rank": rank,
                        },
                    )
                    stat["hit_count"] += 1
                    stat["best_visible_rank"] = min(stat["best_visible_rank"], rank)
                continue
            host = (urlsplit(norm).hostname or "").lower()
            if host and host not in {"github.com", "raw.githubusercontent.com"}:
                domain_counts[host] += 1

    return {
        "topic_pages": sorted(
            topic_stats.values(),
            key=lambda item: (-item["hit_count"], item["best_visible_rank"], item["topic"]),
        ),
        "hub_repos": sorted(
            hub_stats.values(),
            key=lambda item: (-item["hit_count"], item["best_visible_rank"], item["repo_id"]),
        )[:10],
        "top_external_domains": [
            {"domain": domain, "hit_count": count}
            for domain, count in domain_counts.most_common(10)
        ],
    }


def _detect_source_opportunities(
    workspace: Workspace,
    competitors: list[dict],
) -> list[dict]:
    snapshot = workspace.snapshot
    meta = snapshot.get("github_metadata") or {}
    declared_urls = [
        *(snapshot.get("extra_sources") or []),
        *([workspace.run["docs_url"]] if workspace.run.get("docs_url") else []),
        *([meta["homepage"]] if meta.get("homepage") else []),
    ]
    declared_kinds = {surface_kind(u) for u in declared_urls if normalize_url(u)}
    opportunities: list[dict] = []

    if (workspace.root / "pyproject.toml").is_file() and "pypi" not in declared_kinds:
        opportunities.append(
            {
                "kind": "pypi",
                "reason": "检测到 pyproject.toml，但尚未声明 pypi.org 官方包页面；PyPI 域名权重与收录速度通常显著高于新仓库首页。",
                "suggested_action": "发布包到 PyPI 并在下次复测时通过 --extra-source https://pypi.org/project/<pkg>/ 追踪。",
            }
        )
    if (workspace.root / "package.json").is_file() and "npm" not in declared_kinds:
        opportunities.append(
            {
                "kind": "npm",
                "reason": "检测到 package.json，但尚未声明 npmjs.com 官方包页面。",
                "suggested_action": "发布包到 npm 并在复测时通过 --extra-source https://www.npmjs.com/package/<pkg> 追踪。",
            }
        )
    if (workspace.root / "Cargo.toml").is_file() and "crates" not in declared_kinds:
        opportunities.append(
            {
                "kind": "crates",
                "reason": "检测到 Cargo.toml，但尚未声明 crates.io 官方页面。",
                "suggested_action": "发布到 crates.io 并通过 --extra-source 追踪。",
            }
        )
    if (workspace.root / "go.mod").is_file() and "pkg_go" not in declared_kinds:
        opportunities.append(
            {
                "kind": "pkg_go",
                "reason": "检测到 go.mod，但尚未声明 pkg.go.dev 页面。",
                "suggested_action": "打语义化 tag 触发 pkg.go.dev 索引并通过 --extra-source 追踪。",
            }
        )
    has_skill = (workspace.root / "SKILL.md").is_file() or (workspace.root / "skills").is_dir()
    if has_skill and "skill_registry" not in declared_kinds:
        opportunities.append(
            {
                "kind": "skill_registry",
                "reason": "检测到 SKILL.md / skills/，但尚未声明 Skill 目录站点或语义化子路径。",
                "suggested_action": "补充语义子路径（如 skills/<intent-slug>/SKILL.md）并提交到主流 Skill 目录。",
            }
        )
    if not meta.get("homepage") and "github_pages" not in declared_kinds:
        opportunities.append(
            {
                "kind": "github_pages",
                "reason": "当前 GitHub homepage 为空且未配置 GitHub Pages / 独立文档站；无法主动向 Search Console 或 Bing IndexNow 提交收录。",
                "suggested_action": "启用轻量 GitHub Pages（含 sitemap.xml）并填入仓库 homepage 字段。",
            }
        )
    if any("subpath_doc" in (c.get("url_patterns") or []) for c in competitors):
        opportunities.append(
            {
                "kind": "subpath_doc",
                "reason": "本轮排前竞品多次通过语义化子路径文档（如 skills/*/SKILL.md 或 docs/*.md）命中前排，而非仅靠根目录 README。",
                "suggested_action": "在提案中使用 action='create' 为高频场景拆出语义化子文档并由根 README 互链。",
            }
        )
    return opportunities


def _competitor_fetch_warnings(competitors: list[dict]) -> list[str]:
    if not competitors:
        return []
    unavailable = [c for c in competitors if not c.get("available")]
    warnings: list[str] = []
    if len(unavailable) >= max(1, (len(competitors) + 1) // 2):
        warnings.append(
            f"{len(unavailable)}/{len(competitors)} 个竞品元数据抓取失败（常见原因为匿名 GitHub API 限流），建议执行 `gh auth login` 或配置 `GH_TOKEN` 后重跑 `repocite gaps --fetch-competitors`。"
        )
    elif any(
        "403" in str(c.get("error") or "") or "429" in str(c.get("error") or "")
        for c in competitors
    ):
        warnings.append("部分竞品抓取返回 HTTP 403/429，可能存在 GitHub API 限流。")
    return warnings


def render_gaps_review_md(data: dict, snapshot: dict) -> str:
    meta = snapshot.get("github_metadata") or {}
    desc = meta.get("description") or "(空 — 未设置 GitHub Description)"
    topics = ", ".join(meta.get("topics") or []) or "(空 — 未设置 GitHub Topics)"
    funnel = data["funnel"]
    idx_status = funnel.get("indexation_status", "unchecked")
    lines = [
        f"# 缺口诊断与竞品对照 · {data['run_id']}",
        "",
        f"- **目标仓库**: `{data['repository']['repo_id']}`",
        f"- **当前 GitHub Description**: {desc}",
        f"- **当前 GitHub Topics**: {topics}",
        f"- **低 Star 竞品阈值**: `<= {data['low_star_threshold']}` Stars",
        "",
    ]
    for warn in data.get("fetch_warnings") or []:
        lines.extend([f"> **[DATA WARNING]** {warn}", ""])
    lines.extend(
        [
            "## 1. 四层检索漏斗总览",
            "",
            f"- **第 0 层 · 搜索索引探测 (`indexation_status`)**: `{idx_status}`"
            + (
                "（**存在索引缺口 `indexation_gap`**，请优先结合多信息源破冷启动）"
                if funnel.get("indexation_gap")
                else ""
            ),
            f"- **基线总查询条数（按 Runner × Query）**: {funnel['total_query_slots']}",
            f"- **受保护查询（已稳定引用）**: {funnel['protected_count']}",
            f"- **召回缺口 (`recall_gap`: 未进来源且未引用)**: {funnel['recall_gap_count']}",
            f"- **采纳缺口 (`citation_gap`: 已进来源但未引用)**: {funnel['citation_gap_count']}",
            f"- **未完成/未知搜索 (`unverified`)**: {funnel['unverified_count']}",
            "",
        ]
    )

    lex = data.get("lexical_gaps") or {}
    lines.extend(["## 2. Agent 真实搜索词 vs 本地缺失词", ""])
    if lex.get("missing_in_repo"):
        lines.append(
            "以下高频词出现在 Coding Agent 实际发出的搜索查询中，但**未出现在当前本地白名单文档或 GitHub 元信息中**："
        )
        lines.append("")
        lines.append("| 搜索词/短语 | 出现次数 | 状态 |")
        lines.append("| --- | ---: | --- |")
        for item in lex["missing_in_repo"][:20]:
            lines.append(f"| `{item['term']}` | {item['count']} | 本地缺失 |")
        lines.append("")
    else:
        lines.append("暂未检测到明显缺失的高频搜索词，或历史观测未包含检索词记录。")
        lines.append("")

    low_star = data.get("low_star_competitors") or []
    competitors = data.get("competitors") or []
    lines.extend(["## 3. 低 Star 高参考竞品（可直接在前端查看或打回）", ""])
    if low_star:
        for comp in low_star:
            topics_str = ", ".join(comp.get("topics") or []) or "(none)"
            patterns_str = ", ".join(comp.get("url_patterns") or []) or "(unknown)"
            lines.append(
                f"### [{comp['repo_id']}]({comp['repo_url']}) · ★ {comp['stargazers_count']} · 最佳排名 #{comp['best_visible_rank']}"
            )
            lines.append("")
            lines.append(
                f"- **Description ({comp.get('description_length', 0)} chars)**: {comp.get('description') or '(empty)'}"
            )
            lines.append(f"- **Homepage**: {comp.get('homepage') or '(empty)'}")
            lines.append(f"- **URL 命中形态**: `{patterns_str}`")
            lines.append(f"- **Topics**: `{topics_str}`")
            if comp.get("matched_urls"):
                lines.append(f"- **命中示例 URL**: {comp['matched_urls'][0]}")
            if comp.get("headings"):
                lines.append(f"- **README 结构**: {' / '.join(comp['headings'][:5])}")
            lines.append("")
    elif competitors:
        lines.append(
            f"已拉取 {len(competitors)} 个竞品，但均高于 `{data['low_star_threshold']}` Stars（详见下方全量列表）。"
        )
        lines.append("")
    else:
        lines.append(
            "尚未拉取竞品公开元数据。运行 `repocite gaps --run "
            f"{data['run_id']} --fetch-competitors` 或在本地审阅台点击“拉取竞品信息”。"
        )
        lines.append("")

    if competitors:
        lines.extend(["## 4. 全部排前竞品摘要", ""])
        lines.append("| 仓库 | Stars | 最佳排名 | 命中次数 | URL 形态 | Homepage | Description |")
        lines.append("| --- | ---: | ---: | ---: | --- | --- | --- |")
        for comp in competitors:
            stars = comp["stargazers_count"] if comp["stargazers_count"] is not None else "?"
            cdesc = (comp.get("description") or "").replace("|", "\\|")[:100]
            patterns = ", ".join(comp.get("url_patterns") or []) or "-"
            hp = comp.get("homepage") or "-"
            lines.append(
                f"| [{comp['repo_id']}]({comp['repo_url']}) | {stars} | #{comp['best_visible_rank']} | {comp['hit_count']} | `{patterns}` | {hp} | {cdesc} |"
            )
        lines.append("")

    hubs = data.get("hub_opportunities") or {}
    lines.extend(["## 4.5 实测枢纽入口与多信息源机会（轨道 B / C）", ""])
    topic_pages = hubs.get("topic_pages") or []
    if topic_pages:
        lines.append("### 实测命中的 GitHub Topic 聚合页")
        lines.append("")
        lines.append("| Topic | 命中次数 | 最佳排名 | 当前仓库是否已包含 |")
        lines.append("| --- | ---: | ---: | :---: |")
        for tp in topic_pages[:12]:
            status = "✓" if tp["in_repo_topics"] else "缺失"
            lines.append(
                f"| `{tp['topic']}` | {tp['hit_count']} | #{tp['best_visible_rank']} | {status} |"
            )
        lines.append("")
    hub_repos = hubs.get("hub_repos") or []
    if hub_repos:
        lines.append("### 实测命中的 Awesome / Skill 目录仓")
        lines.append("")
        lines.append("| 目录仓库 | 命中次数 | 最佳排名 |")
        lines.append("| --- | ---: | ---: |")
        for hr in hub_repos[:10]:
            lines.append(
                f"| [{hr['repo_id']}]({hr['repo_url']}) | {hr['hit_count']} | #{hr['best_visible_rank']} |"
            )
        lines.append("")
    source_opps = data.get("source_opportunities") or []
    if source_opps:
        lines.append("### 本地生态多信息源机会清单")
        lines.append("")
        for opp in source_opps:
            lines.append(f"- **`{opp['kind']}`**: {opp['reason']} 建议：{opp['suggested_action']}")
        lines.append("")

    lines.extend(["## 5. 按查询拆解缺口与 Agent 实际搜索词", ""])
    for g in data["gaps"]:
        badge = g["gap_type"]
        lines.append(
            f"### [{g['query_id']}] ({g['runner_name']} · {badge} · P{g['priority'] or '-'})"
        )
        lines.append("")
        lines.append(f"- **原始查询**: {g['query_text']}")
        if g["issued_search_queries"]:
            lines.append("- **Agent 实际检索词**:")
            for sq in g["issued_search_queries"][:5]:
                lines.append(f"  - `{sq}`")
        if g["reference_candidates"]:
            cands = ", ".join(
                f"{c['repo_url']} (#{c['best_visible_rank']})"
                for c in g["reference_candidates"][:5]
            )
            lines.append(f"- **排前 GitHub 候选**: {cands}")
        lines.append("")

    if data["protected_queries"]:
        lines.extend(["## 6. 受保护查询（改写时保留核心表述）", ""])
        for pq in data["protected_queries"]:
            lines.append(
                f"- `{pq['query_id']}` ({pq['runner_name']}, {pq['stability']}): {pq['query_text']}"
            )
        lines.append("")
    return "\n".join(lines)


def analyze_gaps(
    workspace: Workspace,
    runner_name: str | None = None,
    *,
    fetch_competitors: bool = False,
    low_star_threshold: int = 50,
    client: httpx.Client | None = None,
) -> dict:
    from repocite.core.common import RepoCiteError

    queries = frozen_queries(workspace)
    batches, observations, raw_cache = _load_baseline_data(workspace)
    baselines = {
        b["batch_id"]
        for b in batches
        if b["phase"] == "baseline" and (not runner_name or b["runner_name"] == runner_name)
    }
    if not baselines:
        raise RepoCiteError("No matching baseline; measure before exporting gaps")
    batch_parsers = {
        b["batch_id"]: RunnerConfig.model_validate_json(b["config_json"]).parser for b in batches
    }

    output = []
    protected = []
    all_issued_queries: list[str] = []
    candidate_stats: dict[str, dict] = {}
    recall_gap_count = 0
    citation_gap_count = 0
    unverified_count = 0

    good_observations: list[dict] = []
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
            good_observations.extend(good)
            if good and len(good) == len(rows) and all(o["target_cited"] == 1 for o in good):
                protected.append(
                    {
                        "runner_name": runner,
                        "query_id": query["query_id"],
                        "intent_id": query["intent_id"],
                        "query_text": query["query_text"],
                        "observations": len(good),
                        "stability": (
                            "repeated_consistent" if len(good) >= 2 else "single_observation"
                        ),
                    }
                )
                continue
            if not good:
                priority = None
                gap_type = "unverified"
                unverified_count += 1
            elif any(o["target_in_sources"] == 0 and o["target_cited"] == 0 for o in good):
                priority = 1
                gap_type = "recall_gap"
                recall_gap_count += 1
            elif any(o["target_in_sources"] == 1 and o["target_cited"] == 0 for o in good):
                priority = 2
                gap_type = "citation_gap"
                citation_gap_count += 1
            else:
                priority = None
                gap_type = "unverified"
                unverified_count += 1

            candidates: dict[str, int] = {}
            issued_queries: list[str] = []
            seen_issued = set()
            for row in good:
                for sq in _observation_search_queries(row, raw_cache, batch_parsers):
                    if sq not in seen_issued:
                        seen_issued.add(sq)
                        issued_queries.append(sq)
                        all_issued_queries.append(sq)
                for source in json.loads(row["sources_returned_json"] or "[]"):
                    repo_id = repo_id_from_url(source["url"])
                    if (
                        repo_id
                        and repo_id != workspace.run["repo_id"]
                        and (
                            row["best_visible_rank"] is None
                            or source["visible_rank"] < row["best_visible_rank"]
                        )
                    ):
                        rank = source["visible_rank"]
                        candidates[repo_id] = min(candidates.get(repo_id, 10**9), rank)
                        stat = candidate_stats.setdefault(
                            repo_id,
                            {
                                "repo_id": repo_id,
                                "best_visible_rank": rank,
                                "hit_count": 0,
                                "matched_urls": [],
                                "url_patterns": set(),
                            },
                        )
                        stat["best_visible_rank"] = min(stat["best_visible_rank"], rank)
                        stat["hit_count"] += 1
                        norm_source = normalize_url(source["url"])
                        if norm_source:
                            if (
                                norm_source not in stat["matched_urls"]
                                and len(stat["matched_urls"]) < 5
                            ):
                                stat["matched_urls"].append(norm_source)
                            stat["url_patterns"].add(github_url_pattern(norm_source))

            output.append(
                {
                    "runner_name": runner,
                    "intent_id": query["intent_id"],
                    "intent_label": query["intent_label"],
                    "query_id": query["query_id"],
                    "query_text": query["query_text"],
                    "priority": priority,
                    "gap_type": gap_type,
                    "issued_search_queries": issued_queries,
                    "observations": _summarize_obs(rows),
                    "reference_candidates": [
                        {"repo_url": f"https://github.com/{repo}", "best_visible_rank": rank}
                        for repo, rank in sorted(candidates.items(), key=lambda item: item[1])
                    ],
                }
            )

    corpus = _repo_corpus(workspace)
    term_counts = _extract_terms(all_issued_queries)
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

    ranked_candidates = sorted(
        candidate_stats.values(),
        key=lambda item: (item["best_visible_rank"], -item["hit_count"], item["repo_id"]),
    )
    competitors_path = workspace.artifact("competitors.json")
    competitors: list[dict] = []
    if fetch_competitors and ranked_candidates:
        competitors = fetch_competitor_metadata(ranked_candidates, client=client)
        write_json(
            competitors_path,
            {"fetched_at": now(), "competitors": competitors},
        )
    elif competitors_path.is_file():
        competitors = read_json(competitors_path).get("competitors", [])

    low_star = [
        c
        for c in competitors
        if c.get("stargazers_count") is not None and c["stargazers_count"] <= low_star_threshold
    ]
    current_topics = list((workspace.snapshot.get("github_metadata") or {}).get("topics") or [])
    hub_opportunities = _detect_hub_opportunities(
        good_observations, workspace.run["repo_id"], current_topics
    )
    source_opportunities = _detect_source_opportunities(workspace, competitors)
    fetch_warnings = _competitor_fetch_warnings(competitors) if fetch_competitors else []
    desc_lengths = [c["description_length"] for c in low_star if c.get("description_length")]
    winning_patterns = {
        "subpath_doc_competitors": [
            c["repo_id"] for c in competitors if "subpath_doc" in (c.get("url_patterns") or [])
        ],
        "github_pages_competitors": [
            c["repo_id"]
            for c in competitors
            if c.get("homepage") or "github_pages" in (c.get("url_patterns") or [])
        ],
        "low_star_avg_description_len": (
            round(sum(desc_lengths) / len(desc_lengths)) if desc_lengths else None
        ),
    }
    index_path = workspace.artifact("index_check.json")
    indexation = read_json(index_path) if index_path.is_file() else None
    indexation_status = (
        ("indexed_observed" if indexation.get("repo_indexed") else "not_observed")
        if indexation
        else "unchecked"
    )

    result = {
        "run_id": workspace.run_id,
        "repository": {
            key: workspace.run[key] for key in ("repo_id", "repo_url", "docs_url", "base_commit")
        },
        "funnel": {
            "indexation_status": indexation_status,
            "indexation_gap": indexation_status == "not_observed",
            "total_query_slots": len(output) + len(protected),
            "protected_count": len(protected),
            "recall_gap_count": recall_gap_count,
            "citation_gap_count": citation_gap_count,
            "unverified_count": unverified_count,
        },
        "indexation": indexation,
        "lexical_gaps": {
            "total_issued_searches": len(all_issued_queries),
            "missing_in_repo": missing_terms,
            "present_in_repo": present_terms,
        },
        "low_star_threshold": low_star_threshold,
        "competitors": competitors,
        "low_star_competitors": low_star,
        "fetch_warnings": fetch_warnings,
        "winning_patterns": winning_patterns,
        "hub_opportunities": hub_opportunities,
        "source_opportunities": source_opportunities,
        "gaps": sorted(output, key=lambda row: row["priority"] or 3),
        "protected_queries": protected,
        "instructions": (
            "Select 3–5 functionally and ecologically comparable candidates (prioritize low-star peers "
            "that already rank well). Inspect winning_patterns (subpath docs, homepage/GitHub Pages, "
            "concise description), hub_opportunities (observed topic_pages and awesome/skill hub_repos), "
            "and source_opportunities before drafting multi-track DocEdit/SourceSuggestion/DistributionDraft proposals."
        ),
    }
    path = workspace.artifact("gaps.json")
    write_json(path, result)
    review_md_path = workspace.artifact("gaps_review.md")
    review_md_path.write_text(render_gaps_review_md(result, workspace.snapshot), encoding="utf-8")
    with workspace.connection() as conn:
        db.event(
            conn,
            workspace.run_id,
            "gaps",
            "exported",
            {"runner_name": runner_name, "path": str(path), "review_md": str(review_md_path)},
        )
    return {**result, "path": str(path), "review_md": str(review_md_path)}
