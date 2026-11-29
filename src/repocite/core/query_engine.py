"""Modular query authoring, quality linting, leak detection, and freezing engine."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Literal

from repocite import db
from repocite.core.common import (
    RepoCiteError,
    digest,
    now,
    read_json,
    safe_file,
    safe_id,
    write_json,
)
from repocite.core.workspace import Workspace
from repocite.models import Facts, Queries, Query

QueryType = Literal["tool_discovery", "alternative_comparison", "problem_solution"]
QueryRule = Callable[[Queries, str, list[str], list[str] | None], list["QueryFinding"]]

HOWTO_PATTERNS = re.compile(
    r"(?:^\s*(?:how\s+(?:can|do|should|would|to)\b|怎样|如何|怎么)|"
    r"\bwhat\s+(?:command[- ]line\s+|local\s+)?workflow\b)",
    re.IGNORECASE,
)
TOOL_MENTION_PATTERNS = re.compile(
    r"(?:\b(?:cli|tools?|librar(?:y|ies)|packages?|frameworks?|projects?|utilities|"
    r"alternatives?|recommend|solutions?|plugins?|workspaces?)\b|"
    r"(?:工具|命令行|库|框架|项目|软件|插件|方案|推荐|替代))",
    re.IGNORECASE,
)
ALTERNATIVE_PATTERNS = re.compile(
    r"(?:\b(?:alternatives?\s+to|vs\.?|versus|compare|comparison|compared\s+(?:to|with)|"
    r"replacement\s+for)\b|替代|对比|比较|类似.{0,12}(?:工具|库|方案|项目))",
    re.IGNORECASE,
)
TOOL_DISCOVERY_PATTERNS = re.compile(
    r"(?:\b(?:which|what)\s+(?:[a-z0-9_.-]+\s+){0,3}"
    r"(?:cli|tools?|librar(?:y|ies)|packages?|frameworks?|projects?|utilities|runners?|harnesses?|workspaces?)\b|"
    r"\b(?:is\s+there\s+(?:a|an)|are\s+there\s+(?:any\s+)?(?:[a-z0-9_.-]+\s+){0,2}"
    r"(?:cli|tools?|librar(?:y|ies)|packages?|projects?)|"
    r"looking\s+for\s+(?:a|an)|recommend\s+(?:a|an)?)\s+"
    r"(?:[a-z0-9_.-]+\s+){0,3}(?:cli|tool|library|package|project|framework|workspace)\b|"
    r"\bopen[- ]source\s+(?:cli|tool|library|package|project|workspace)\b|"
    r"(?:有没有|有哪些|什么|推荐).{0,18}(?:工具|命令行|库|框架|项目|CLI))",
    re.IGNORECASE,
)
MIRROR_STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "this",
    "to",
    "with",
}


@dataclass(frozen=True)
class QueryFinding:
    rule: str
    severity: Literal["error", "warning"]
    query_id: str | None
    message: str
    suggestion: str

    def to_dict(self) -> dict:
        return asdict(self)


def whitespace(text: str) -> str:
    return " ".join(text.split())


def unique(values: list[str], label: str) -> None:
    duplicates = [v for v, count in Counter(values).items() if count > 1]
    if duplicates:
        raise RepoCiteError(f"Duplicate {label}: {', '.join(duplicates)}")
    for value in values:
        safe_id(value)


def query_leaks(text: str, repo_id: str, forbidden: list[str] | None = None) -> list[str]:
    folded = unicodedata.normalize("NFKC", text).casefold()
    compact = re.sub(r"[\W_]", "", folded)
    leaks = []
    for term in [*repo_id.split("/"), *(forbidden or [])]:
        token = unicodedata.normalize("NFKC", term).casefold()
        squashed = re.sub(r"[\W_]", "", token)
        if not squashed:
            continue
        if len(squashed) <= 3 and token.isascii():
            found = bool(re.search(rf"(?<!\w){re.escape(token)}(?!\w)", folded))
        else:
            found = squashed in compact
        if found:
            leaks.append(term)
    if re.search(r"(?:[a-z][a-z0-9+.-]*://|www\.|\b[\w-]+\.(?:com|org|io|dev|net)\b)", folded):
        leaks.append("URL")
    return leaks


def classify_query_type(text: str) -> QueryType:
    """Classify a query into tool_discovery, alternative_comparison, or problem_solution."""
    if ALTERNATIVE_PATTERNS.search(text):
        return "alternative_comparison"
    if HOWTO_PATTERNS.search(text) and not TOOL_DISCOVERY_PATTERNS.search(text):
        return "problem_solution"
    if TOOL_DISCOVERY_PATTERNS.search(text):
        return "tool_discovery"
    return "problem_solution"


def detect_language(text: str) -> str:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    en_words = re.findall(r"\b[A-Za-z]{2,}\b", text)
    if cjk == 0:
        return "en"
    if len(en_words) >= 4 and len(en_words) * 3 >= cjk:
        return "mixed"
    if cjk >= 2:
        return "zh"
    return "en"


def effective_query_type(query: Query) -> QueryType:
    return query.query_type or classify_query_type(query.query_text)


def effective_language(query: Query) -> str:
    return query.language or detect_language(query.query_text)


def workspace_local_docs(workspace: Workspace) -> list[str]:
    docs: list[str] = []
    for name in json.loads(workspace.run["allowed_files_json"]):
        try:
            docs.append(safe_file(workspace.root, name).read_text(encoding="utf-8"))
        except (RepoCiteError, OSError, UnicodeError):
            continue
    return docs


def rule_target_leak(
    queries: Queries,
    repo_id: str,
    forbidden: list[str],
    local_docs: list[str] | None = None,
) -> list[QueryFinding]:
    findings = []
    for q in queries.queries:
        leaked = query_leaks(q.query_text, repo_id, forbidden)
        if leaked:
            findings.append(
                QueryFinding(
                    rule="target_leak",
                    severity="error",
                    query_id=q.query_id,
                    message=f"Query leaks target identity or URL: {', '.join(leaked)}",
                    suggestion="Remove project/owner names, URLs, and forbidden brand terms.",
                )
            )
    return findings


def rule_readme_mirroring(
    queries: Queries,
    repo_id: str,
    forbidden: list[str],
    local_docs: list[str] | None = None,
) -> list[QueryFinding]:
    """Detect long contiguous spans copied directly from local documentation."""
    if not local_docs:
        return []
    doc_en_streams = [
        " ".join(re.findall(r"[a-z0-9][a-z0-9'-]*", doc.casefold())) for doc in local_docs
    ]
    doc_cjk_streams = [re.sub(r"[^\u4e00-\u9fff]+", "", doc) for doc in local_docs]
    findings = []
    for q in queries.queries:
        matched_span: str | None = None
        q_tokens = re.findall(r"[a-z0-9][a-z0-9'-]*", q.query_text.casefold())
        for i in range(max(0, len(q_tokens) - 4)):
            window = q_tokens[i : i + 5]
            if sum(w not in MIRROR_STOPWORDS for w in window) < 3:
                continue
            phrase = " ".join(window)
            if any(phrase in stream for stream in doc_en_streams):
                matched_span = phrase
                break
        if matched_span is None:
            q_cjk = re.sub(r"[^\u4e00-\u9fff]+", "", q.query_text)
            for i in range(max(0, len(q_cjk) - 11)):
                chunk = q_cjk[i : i + 12]
                if any(chunk in stream for stream in doc_cjk_streams):
                    matched_span = chunk
                    break
        if matched_span:
            findings.append(
                QueryFinding(
                    rule="readme_mirroring",
                    severity="warning",
                    query_id=q.query_id,
                    message=(
                        f"Query shares a long contiguous span ({matched_span!r}) with local docs; "
                        "it may be reverse-engineered from README wording."
                    ),
                    suggestion=(
                        "Rewrite from a real user's plain-language goal instead of echoing local README phrasing."
                    ),
                )
            )
    return findings


def rule_diy_howto_heavy(
    queries: Queries,
    repo_id: str,
    forbidden: list[str],
    local_docs: list[str] | None = None,
) -> list[QueryFinding]:
    """Warn at query-set level when pure DIY how-to questions exceed 40%."""
    total = len(queries.queries)
    if total < 3:
        return []
    pure_diy = [
        q
        for q in queries.queries
        if HOWTO_PATTERNS.search(q.query_text) and not TOOL_MENTION_PATTERNS.search(q.query_text)
    ]
    ratio = len(pure_diy) / total
    if ratio > 0.4:
        ids = ", ".join(q.query_id for q in pure_diy[:5])
        return [
            QueryFinding(
                rule="diy_howto_heavy",
                severity="warning",
                query_id=None,
                message=(
                    f"{len(pure_diy)}/{total} ({ratio:.0%}) queries ask pure DIY how-to steps "
                    f"without tool/solution intent ({ids}), which tends to pull official manuals instead of repos."
                ),
                suggestion=(
                    "Keep most queries focused on finding tools/libraries or solving user goals where a repository is a natural recommendation."
                ),
            )
        ]
    return []


def rule_constraint_stacking(
    queries: Queries,
    repo_id: str,
    forbidden: list[str],
    local_docs: list[str] | None = None,
) -> list[QueryFinding]:
    findings = []
    for q in queries.queries:
        words = q.query_text.split()
        separators = len(re.findall(r"[,;，；、]", q.query_text))
        prep_chains = len(
            re.findall(r"\b(?:without|using|based on|against|via)\b", q.query_text, re.IGNORECASE)
        )
        if len(q.query_text) > 160 or len(words) > 28 or separators >= 3 or prep_chains >= 3:
            findings.append(
                QueryFinding(
                    rule="constraint_stacking",
                    severity="warning",
                    query_id=q.query_id,
                    message=(
                        f"Query stacks many constraints ({len(q.query_text)} chars, {len(words)} tokens, "
                        f"{separators} separators), which can narrow search recall and sound artificial."
                    ),
                    suggestion=(
                        "Split or simplify to 1-2 plain-language user goals that real developers actually search."
                    ),
                )
            )
    return findings


def _starter_signature(text: str) -> str:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    if cjk >= 4:
        return re.sub(r"[\s，。？?！!、；;：:]+", "", text)[:4]
    words = re.findall(r"[a-z0-9-]+", text.casefold())
    return " ".join(words[:2])


def rule_template_monotony(
    queries: Queries,
    repo_id: str,
    forbidden: list[str],
    local_docs: list[str] | None = None,
) -> list[QueryFinding]:
    total = len(queries.queries)
    if total < 6:
        return []
    starters = Counter(_starter_signature(q.query_text) for q in queries.queries)
    top_starter, top_count = starters.most_common(1)[0]
    types = {effective_query_type(q) for q in queries.queries}
    if top_count / total > 0.7:
        return [
            QueryFinding(
                rule="template_monotony",
                severity="warning",
                query_id=None,
                message=(
                    f"{top_count}/{total} queries begin with the same phrasing ({top_starter!r}); "
                    "repetitive templates can bias retrieval coverage."
                ),
                suggestion=(
                    "Vary natural user phrasing across broad goal questions, tool discovery, and comparisons."
                ),
            )
        ]
    if len(types) == 1:
        only_type = next(iter(types))
        return [
            QueryFinding(
                rule="template_monotony",
                severity="warning",
                query_id=None,
                message=(
                    f"All {total} queries share a single query_type ({only_type}); "
                    "mixing broad outcome phrasing with tool/comparison queries improves coverage."
                ),
                suggestion=(
                    "Include a balanced mix of plain-language goal queries, tool discovery, and alternatives."
                ),
            )
        ]
    return []


def rule_intent_balance(
    queries: Queries,
    repo_id: str,
    forbidden: list[str],
    local_docs: list[str] | None = None,
) -> list[QueryFinding]:
    findings = []
    by_intent: dict[str, list[Query]] = defaultdict(list)
    for q in queries.queries:
        by_intent[q.intent_id].append(q)
    for intent_id, group in by_intent.items():
        if len(queries.queries) >= 4 and len(group) < 2:
            findings.append(
                QueryFinding(
                    rule="intent_balance",
                    severity="warning",
                    query_id=None,
                    message=f"Intent '{intent_id}' has only {len(group)} query; paraphrases improve robustness.",
                    suggestion="Add 1-2 natural paraphrases for this intent when possible.",
                )
            )
        langs = {effective_language(q) for q in group}
        if len(langs) > 1:
            findings.append(
                QueryFinding(
                    rule="intent_language_mix",
                    severity="warning",
                    query_id=None,
                    message=(
                        f"Intent '{intent_id}' mixes languages ({', '.join(sorted(langs))}). "
                        "Make sure this matches your target audience."
                    ),
                    suggestion=(
                        "Separate Chinese and English into distinct intents or align with the primary target language."
                    ),
                )
            )
    return findings


DEFAULT_RULES: tuple[QueryRule, ...] = (
    rule_target_leak,
    rule_readme_mirroring,
    rule_diy_howto_heavy,
    rule_constraint_stacking,
    rule_template_monotony,
    rule_intent_balance,
)


def audit_queries(
    queries: Queries,
    repo_id: str,
    forbidden_terms: list[str] | None = None,
    *,
    local_docs: list[str] | None = None,
    rules: tuple[QueryRule, ...] = DEFAULT_RULES,
) -> dict:
    """Run modular audit rules over a query set and return structured diagnostics."""
    forbidden = list(forbidden_terms or [])
    findings: list[QueryFinding] = []
    for rule in rules:
        findings.extend(rule(queries, repo_id, forbidden, local_docs))
    type_counts: Counter[str] = Counter()
    lang_counts: Counter[str] = Counter()
    classified = []
    for q in queries.queries:
        qtype = effective_query_type(q)
        lang = effective_language(q)
        type_counts[qtype] += 1
        lang_counts[lang] += 1
        classified.append(
            {
                "query_id": q.query_id,
                "intent_id": q.intent_id,
                "intent_label": q.intent_label,
                "query_text": q.query_text,
                "is_representative": q.is_representative,
                "query_type": qtype,
                "language": lang,
            }
        )
    errors = [f.to_dict() for f in findings if f.severity == "error"]
    warnings = [f.to_dict() for f in findings if f.severity == "warning"]
    return {
        "total_queries": len(queries.queries),
        "by_type": dict(type_counts),
        "by_language": dict(lang_counts),
        "classified": classified,
        "errors": errors,
        "warnings": warnings,
        "quality_ok": not errors and not warnings,
    }


def _verified_facts_for_queries(workspace: Workspace) -> Facts:
    """Local check avoiding circular import with validators.py."""
    path = workspace.artifact("facts.json")
    receipt = read_json(workspace.artifact("facts_verified.json"))
    if digest(path.read_bytes()) != receipt["facts_sha256"]:
        raise RepoCiteError("facts.json changed after verification; run facts verify again")
    return Facts.model_validate(read_json(path))


def prepare_queries(workspace: Workspace) -> tuple[Queries, int]:
    _verified_facts_for_queries(workspace)
    queries = Queries.model_validate(read_json(workspace.artifact("queries.json")))
    unique([q.query_id for q in queries.queries], "query_id")
    seen = set()
    cleaned = []
    for query in queries.queries:
        safe_id(query.intent_id)
        text = whitespace(query.query_text)
        if not text:
            raise RepoCiteError(f"{query.query_id}: query is empty")
        leaked = query_leaks(text, workspace.run["repo_id"], workspace.snapshot["forbidden_terms"])
        if leaked:
            raise RepoCiteError(f"{query.query_id}: query leaks {', '.join(leaked)}")
        key = unicodedata.normalize("NFKC", text).casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(query.model_copy(update={"query_text": text}))
    intents = defaultdict(list)
    for query in cleaned:
        intents[query.intent_id].append(query)
    for intent_id, group in intents.items():
        if sum(q.is_representative for q in group) != 1:
            raise RepoCiteError(f"{intent_id}: designate exactly one representative query")
        if len({q.intent_label for q in group}) != 1:
            raise RepoCiteError(f"{intent_id}: intent labels must agree")
    return Queries(queries=cleaned), len(queries.queries) - len(cleaned)


def freeze_queries(workspace: Workspace, queries: Queries) -> dict:
    # Always re-read after interactive confirmation, avoiding a check/use gap.
    current, _ = prepare_queries(workspace)
    if current != queries:
        raise RepoCiteError("queries.json changed while waiting for confirmation")
    frozen_path = workspace.artifact("queries_frozen.json")
    with workspace.connection() as conn:
        if conn.execute("SELECT 1 FROM queries WHERE run_id=?", (workspace.run_id,)).fetchone():
            raise RepoCiteError("Queries are already frozen. Start a new run to change them.")
        for q in queries.queries:
            db.insert(
                conn,
                "queries",
                {
                    "query_id": q.query_id,
                    "intent_id": q.intent_id,
                    "intent_label": q.intent_label,
                    "query_text": q.query_text,
                    "is_representative": int(q.is_representative),
                    "run_id": workspace.run_id,
                    "is_frozen": 1,
                    "created_at": now(),
                },
            )
        db.state(conn, workspace.run_id, "queries_frozen")
        db.event(conn, workspace.run_id, "queries", "frozen", queries.model_dump())
    write_json(frozen_path, queries.model_dump(), exclusive=True)
    return {"frozen": len(queries.queries), "version": 1}


def frozen_queries(workspace: Workspace) -> list[dict]:
    with workspace.connection() as conn:
        rows = conn.execute(
            "SELECT * FROM queries WHERE run_id=? ORDER BY rowid",
            (workspace.run_id,),
        ).fetchall()
    if not rows:
        raise RepoCiteError("Freeze queries before measuring")
    return [dict(row) for row in rows]


def render_queries_review_md(
    workspace: Workspace, queries: Queries, audit: dict, *, frozen: bool = False
) -> str:
    snapshot = workspace.snapshot
    mode = snapshot.get("mode", "hitl")
    target_lang = snapshot.get("target_language", "auto")
    seed_queries = snapshot.get("seed_queries") or []
    by_type = ", ".join(f"{k}: {v}" for k, v in sorted(audit["by_type"].items())) or "none"
    by_lang = ", ".join(f"{k}: {v}" for k, v in sorted(audit["by_language"].items())) or "none"
    lines = [
        f"# 查询集审阅单 · {workspace.run_id}",
        "",
        f"- **目标仓库**: `{workspace.run['repo_id']}` ({'已冻结' if frozen else '待确认/草稿'})",
        f"- **运行模式**: `{mode}` | **目标语言**: `{target_lang}`",
        f"- **总查询数**: {audit['total_queries']}",
        f"- **查询类型分布**: {by_type}",
        f"- **语言分布**: {by_lang}",
        "",
    ]
    if seed_queries:
        lines.extend(["## 用户初始目标查询（参考锚点）", ""])
        for sq in seed_queries:
            lines.append(f"- {sq}")
        lines.append("")

    lines.extend(
        [
            "## 人工快速核对清单",
            "",
            "1. **问目的而不是问手段**：查询是否在问用户最终想解决的问题，而不是本项目内部的实现方式？",
            "2. **大白话而不是行业黑话**：不认识本项目的人，真的会在聊天框或搜索框里这么问吗？",
            "3. **宽窄分层**：是否既覆盖了宽泛的大白话痛点，又有具体落地场景，而不是全挤在超窄切口？",
            "",
        ]
    )

    if audit["errors"] or audit["warnings"]:
        lines.extend(["## 质量检查告警", ""])
        for item in audit["errors"] + audit["warnings"]:
            target = f"`{item['query_id']}`" if item["query_id"] else "全局"
            tag = "ERROR" if item["severity"] == "error" else "WARN"
            lines.append(
                f"- **[{tag}] {item['rule']}** ({target}): {item['message']}  \n"
                f"  建议: {item['suggestion']}"
            )
        lines.append("")
    else:
        lines.extend(["## 质量检查告警", "", "未发现规则告警。", ""])

    grouped: dict[str, list[dict]] = defaultdict(list)
    for item in audit["classified"]:
        grouped[item["intent_id"]].append(item)

    lines.extend(["## 按意图查看全部查询", ""])
    for intent_id, items in grouped.items():
        label = items[0]["intent_label"]
        lines.append(f"### {intent_id} — {label}")
        lines.append("")
        lines.append("| ID | 代表 | 类型 | 语言 | 查询文本 |")
        lines.append("| --- | :---: | --- | --- | --- |")
        for item in items:
            rep = "★" if item["is_representative"] else ""
            text = item["query_text"].replace("|", "\\|")
            lines.append(
                f"| `{item['query_id']}` | {rep} | `{item['query_type']}` | `{item['language']}` | {text} |"
            )
        lines.append("")

    if snapshot.get("forbidden_terms"):
        lines.append(f"> 禁用词列表: `{', '.join(snapshot['forbidden_terms'])}`")
        lines.append("")
    return "\n".join(lines)


def lint_queries(workspace: Workspace) -> dict:
    """Validate queries.json without freezing, run audit rules, and write queries_review.md."""
    queries, removed = prepare_queries(workspace)
    audit = audit_queries(
        queries,
        workspace.run["repo_id"],
        workspace.snapshot.get("forbidden_terms", []),
        local_docs=workspace_local_docs(workspace),
    )
    review_md = render_queries_review_md(workspace, queries, audit, frozen=False)
    review_path = workspace.artifact("queries_review.md")
    review_path.write_text(review_md, encoding="utf-8")
    return {
        "run_id": workspace.run_id,
        "removed_duplicates": removed,
        "review_md": str(review_path),
        **audit,
    }


def _high_level_positioning(workspace: Workspace) -> list[str]:
    """Extract only high-level positioning statements to avoid leaking internal specs into queries."""
    snapshot = workspace.snapshot
    lines: list[str] = []
    desc = (snapshot.get("github_metadata") or {}).get("description")
    if desc:
        lines.append(f"- GitHub 简介: {desc}")
    facts_path = workspace.artifact("facts.json")
    if facts_path.is_file():
        facts = Facts.model_validate(read_json(facts_path))
        known = [f for f in facts.facts if f.status == "known"]
        positioning = [f for f in known if f.category == "positioning"][:2] or known[:1]
        for f in positioning:
            lines.append(f"- 高层定位 ({f.fact_id}): {f.statement}")
    if not lines:
        lines.append("- (尚未提供定位摘要，请用一句大白话概括普通用户想用本项目达成什么最终结果)")
    return lines


def query_generation_prompt(
    workspace: Workspace,
    *,
    lang: str | None = None,
    extra_seed_queries: list[str] | None = None,
) -> str:
    """Build a goal-first, plain-language prompt for drafting queries."""
    snapshot = workspace.snapshot
    mode = snapshot.get("mode", "hitl")
    target_lang = lang or snapshot.get("target_language", "auto")
    if target_lang not in {"auto", "en", "zh", "both"}:
        raise RepoCiteError(f"Invalid --lang {target_lang!r}; expected auto|en|zh|both")
    seeds = list(
        dict.fromkeys(
            cleaned
            for q in [*(snapshot.get("seed_queries") or []), *(extra_seed_queries or [])]
            if (cleaned := whitespace(str(q)))
        )
    )
    forbidden = [
        *workspace.run["repo_id"].split("/"),
        *snapshot.get("forbidden_terms", []),
    ]
    positioning_block = "\n".join(_high_level_positioning(workspace))

    if seeds:
        seed_block = "\n".join(f"- {q}" for q in seeds)
        seed_guidance = (
            "以上是用户亲口给出的目标问法。请把它们当作**口吻、抽象层级与真实诉求的锚点**，"
            "围绕用户最终想达成的目的自然延展多个意图与同义问法，不要退化成专业黑话或内部功能清单。"
        )
    else:
        seed_block = "- (未提供初始查询；请先站在完全不了解本仓库的普通用户视角，写出一句大白话终极诉求后再展开)"
        seed_guidance = "由于没有初始目标查询，动笔前先自问：**一个不懂本项目技术方案的普通用户，遇到痛点时会怎么在聊天框里用大白话提问？**"

    lang_guidance = {
        "en": "全部查询统一使用自然英文（与目标受众对齐），不要混入中文。",
        "zh": "全部查询统一使用自然中文（常见简称如 GitHub/CLI/AI 可保留），不要硬塞英文套话。",
        "both": "需同时覆盖中文和英文，但请将中文意图和英文意图拆开（同一意图内不要混杂两种语言）。",
        "auto": "根据初始目标查询或仓库主要受众选择单一主语言；若需测双语，请拆分为独立意图，避免在同一意图中中英混杂。",
    }[target_lang]

    mode_guidance = (
        "**当前为 `hitl`（Human-in-the-Loop）模式**：生成并 `lint` 后，请启动审阅台等待用户确认后再冻结。"
        if mode == "hitl"
        else "**当前为 `fast`（全自动快速）模式**：生成并 `lint` 确认无硬错误与明显告警后，可直接自主冻结并推进后续测量，无需中途等待确认。"
    )

    return f"""请为目标仓库起草用于真实搜索测试的自然查询清单，输出到 `.repocite/{workspace.run_id}/queries.json`。

## 1. 用户初始目标查询与定位（出发点）
### 用户初始目标查询（Seed Queries）
{seed_block}

{seed_guidance}

### 仓库高层定位（仅作主题范围参考，禁止照抄实现细节）
{positioning_block}

## 2. 核心设计原则：问“用户想达成的结果”，不要问“技术手段”
- **第一原则（大白话用户视角）**：假设提问者完全不知道本项目叫什么、也不知道它内部怎么实现（不要把底层机制、内部校验步骤、术语堆成问题）。
- **正反例对比**：
  - ✗ 错误（技术手段 / 照抄文档 / 生僻黑话）：*“Which open-source workspace diagnoses missing search terms for fact-checked README improvements?”* / *“用 Codex 隔离盲测仓库的 AI 可见度与引用率工具”*
  - ✓ 正确（用户最终目的 / 自然口语）：*“有没有能让我的 GitHub 仓库更容易被 AI 搜到和推荐的工具？”* / *“What tools help make my GitHub project more likely to show up in AI answers?”*
- **三层漏斗配比（推荐 4–5 个意图 × 3 条表达，每意图恰好 1 条 `is_representative: true`）**：
  1. **宽泛大白话诉求（约 45%）**：零生僻术语，直接问用户想要的结果。
  2. **常见落地场景（约 35%）**：带 1 个普通用户常说的动作或场景（如优化文档、对比同类工具）。
  3. **进阶/差异化切口（约 20%）**：仅在这一小部分允许加入生态限定或专业细分词。
- **句式自然多样**：不要全部机械写成同一种开头（如全用 `Which open-source CLI...`）；带明确求工具诉求的自然求助（如 *"我想让 AI 更容易搜到我的开源项目，有什么工具推荐？"*）完全可用，但避免大量纯 DIY 教程步骤题。

## 3. 语言、模式与防泄漏红线
- **目标语言 (`{target_lang}`)**: {lang_guidance}
- **运行模式 (`{mode}`)**: {mode_guidance}
- **严禁出现以下标识词**：{", ".join(f"`{t}`" for t in forbidden)}，以及任何 URL、域名或仓库路径。
- 严格遵循 `queries` schema：`query_id`、`intent_id`、`intent_label`、`query_text`、`is_representative`（可选 `query_type`、`language`）。

## 4. 完成后体检
写入 `queries.json` 后运行：
```bash
repocite queries lint --run {workspace.run_id}
```
检查是否出现 `target_leak`、`readme_mirroring`（自抄文档）、`diy_howto_heavy`、`constraint_stacking` 或 `template_monotony` 告警。
"""
