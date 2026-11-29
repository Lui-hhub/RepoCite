"""Modular query authoring, quality linting, leak detection, and freezing engine."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Literal

from repocite import db
from repocite.core.common import RepoCiteError, digest, now, read_json, safe_id, write_json
from repocite.core.workspace import Workspace
from repocite.models import Facts, Queries, Query

QueryType = Literal["tool_discovery", "alternative_comparison", "problem_solution"]
QueryRule = Callable[[Queries, str, list[str]], list["QueryFinding"]]

HOWTO_PATTERNS = re.compile(
    r"(?:^\s*(?:how\s+(?:can|do|should|would|to)\b|怎样|如何|怎么)|"
    r"\bwhat\s+(?:command[- ]line\s+|local\s+)?workflow\b)",
    re.IGNORECASE,
)
ALTERNATIVE_PATTERNS = re.compile(
    r"(?:\b(?:alternatives?\s+to|vs\.?|versus|compare|comparison|compared\s+(?:to|with)|"
    r"replacement\s+for)\b|替代|对比|比较|类似.{0,12}(?:工具|库|方案|项目))",
    re.IGNORECASE,
)
TOOL_DISCOVERY_PATTERNS = re.compile(
    r"(?:\b(?:which|what)\s+(?:[a-z0-9_.-]+\s+){0,3}"
    r"(?:cli|tools?|librar(?:y|ies)|packages?|frameworks?|projects?|utilities|runners?|harnesses?)\b|"
    r"\b(?:is\s+there\s+(?:a|an)|looking\s+for\s+(?:a|an)|recommend\s+(?:a|an)?)\s+"
    r"(?:[a-z0-9_.-]+\s+){0,3}(?:cli|tool|library|package|project|framework)\b|"
    r"\bopen[- ]source\s+(?:cli|tool|library|package|project)\b|"
    r"(?:有没有|有哪些|什么|推荐).{0,16}(?:工具|命令行|库|框架|项目|CLI))",
    re.IGNORECASE,
)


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


def rule_target_leak(queries: Queries, repo_id: str, forbidden: list[str]) -> list[QueryFinding]:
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


def rule_howto_drift(queries: Queries, repo_id: str, forbidden: list[str]) -> list[QueryFinding]:
    findings = []
    for q in queries.queries:
        if HOWTO_PATTERNS.search(q.query_text) and effective_query_type(q) == "problem_solution":
            findings.append(
                QueryFinding(
                    rule="howto_drift",
                    severity="warning",
                    query_id=q.query_id,
                    message=(
                        "How-to/workflow phrasing often leads agents to official docs or DIY commands "
                        "rather than recommending a third-party GitHub repository."
                    ),
                    suggestion=(
                        "Reframe toward tool discovery (e.g. 'Which open-source CLI/library ...') "
                        "unless you intentionally want to test DIY problem-solution queries."
                    ),
                )
            )
    return findings


def rule_over_specified(queries: Queries, repo_id: str, forbidden: list[str]) -> list[QueryFinding]:
    findings = []
    for q in queries.queries:
        words = q.query_text.split()
        clauses = len(re.findall(r"[,;，；、]", q.query_text))
        if len(q.query_text) > 135 or len(words) > 24 or clauses >= 3:
            findings.append(
                QueryFinding(
                    rule="over_specified",
                    severity="warning",
                    query_id=q.query_id,
                    message=(
                        f"Query is long or stacks multiple constraints "
                        f"({len(q.query_text)} chars, {len(words)} tokens, {clauses} separators), "
                        "which may look reverse-engineered from README internals."
                    ),
                    suggestion=(
                        "Focus on 1-2 core user needs using natural search wording real users type."
                    ),
                )
            )
    return findings


def rule_tool_discovery_ratio(
    queries: Queries, repo_id: str, forbidden: list[str]
) -> list[QueryFinding]:
    total = len(queries.queries)
    if total < 3:
        return []
    discovery = sum(
        effective_query_type(q) in {"tool_discovery", "alternative_comparison"}
        for q in queries.queries
    )
    ratio = discovery / total
    if ratio < 0.6:
        return [
            QueryFinding(
                rule="tool_discovery_ratio",
                severity="warning",
                query_id=None,
                message=(
                    f"Only {discovery}/{total} ({ratio:.0%}) queries target tool discovery or "
                    "alternatives (recommended >= 60%)."
                ),
                suggestion=(
                    "Convert some 'How can I...' queries into 'Which open-source tool/library...' "
                    "or 'Alternatives to...' queries."
                ),
            )
        ]
    return []


def rule_intent_balance(queries: Queries, repo_id: str, forbidden: list[str]) -> list[QueryFinding]:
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
                        "Separate Chinese and English into distinct intents or align with the primary docs language."
                    ),
                )
            )
    return findings


DEFAULT_RULES: tuple[QueryRule, ...] = (
    rule_target_leak,
    rule_howto_drift,
    rule_over_specified,
    rule_tool_discovery_ratio,
    rule_intent_balance,
)


def audit_queries(
    queries: Queries,
    repo_id: str,
    forbidden_terms: list[str] | None = None,
    rules: tuple[QueryRule, ...] = DEFAULT_RULES,
) -> dict:
    """Run modular audit rules over a query set and return structured diagnostics."""
    forbidden = list(forbidden_terms or [])
    findings: list[QueryFinding] = []
    for rule in rules:
        findings.extend(rule(queries, repo_id, forbidden))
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
    by_type = ", ".join(f"{k}: {v}" for k, v in sorted(audit["by_type"].items())) or "none"
    by_lang = ", ".join(f"{k}: {v}" for k, v in sorted(audit["by_language"].items())) or "none"
    lines = [
        f"# 查询集审阅单 · {workspace.run_id}",
        "",
        f"- **目标仓库**: `{workspace.run['repo_id']}` ({'已冻结' if frozen else '待确认/草稿'})",
        f"- **总查询数**: {audit['total_queries']}",
        f"- **查询类型分布**: {by_type}",
        f"- **语言分布**: {by_lang}",
        "",
    ]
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


def query_generation_prompt(workspace: Workspace) -> str:
    """Build a structured prompt template for drafting high-signal queries for this workspace."""
    snapshot = workspace.snapshot
    facts_path = workspace.artifact("facts.json")
    known_facts: list[str] = []
    if facts_path.is_file():
        facts = Facts.model_validate(read_json(facts_path))
        known_facts = [
            f"- [{f.fact_id}] ({f.category}) {f.statement}"
            for f in facts.facts
            if f.status == "known"
        ]
    forbidden = [
        *workspace.run["repo_id"].split("/"),
        *snapshot.get("forbidden_terms", []),
    ]
    facts_block = (
        "\n".join(known_facts) if known_facts else "- (facts.json 尚未创建，请先基于仓库事实编写)"
    )
    return f"""请为目标仓库起草用于盲测 AI 检索曝光的自然查询清单，输出到 `.repocite/{workspace.run_id}/queries.json`。

## 1. 目标约束（防泄漏红线）
- 严禁在任何 `query_text` 中出现以下标识词：{", ".join(f"`{t}`" for t in forbidden)}
- 严禁出现任何 URL、域名或仓库路径。
- 严格遵循 `queries` schema：包含 `query_id`、`intent_id`、`intent_label`、`query_text`、`is_representative`，可选 `query_type`、`language`。

## 2. 结构与比例要求
- 设计 4–5 个核心用户意图（`intent_id`），每个意图编写 3 条自然表达，且**恰好 1 条**标记 `"is_representative": true`。
- **查询类型配比（核心）**：
  - 至少 **60%** 必须属于 `tool_discovery`（明确找工具/CLI/开源库，例如 *"Which open-source CLI..."*、*"有没有本地命令行工具可以..."*）或 `alternative_comparison`（找替代方案/选型对比）；
  - 仅保留少量（<= 40%）`problem_solution`（"How can I..." / "如何..."），避免把 Agent 全部引向官方文档教程而非 GitHub 仓库。
- **禁止“按 README 实现细节倒推造题”**：
  - 从真实用户遇到的上游痛点提问，不要把 3 个以上内部实现步骤或参数限制硬塞进同一句话（单句尽量控制在 135 字符 / 24 个英文词以内）。
- **语言匹配目标市场**：
  - 若目标文档与潜在搜索流量以英文为主，不要在同一个意图中无故混杂中文题；若需测双语，请拆分为独立意图。

## 3. 已核验的仓库已知事实（仅作能力边界参考，勿直接照抄内部实现词）
{facts_block}

## 4. 完成后自检
写入 `queries.json` 后运行：
```bash
repocite queries lint --run {workspace.run_id}
```
检查是否出现 `howto_drift`、`over_specified` 或 `tool_discovery_ratio` 告警，并在人工审阅 `queries_review.md` 或本地审阅台确认后再执行 `repocite queries freeze --run {workspace.run_id}`。
"""
