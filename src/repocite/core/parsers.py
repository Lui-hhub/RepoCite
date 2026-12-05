from __future__ import annotations

import json
import re

from repocite.core.common import RepoCiteError
from repocite.core.url_matcher import classify_url, normalize_url, surface_kind
from repocite.models import RunnerResult, Source

URL_RE = re.compile(r"https?://[^\s<>\[\]{}\"'`]+", re.IGNORECASE)
SEARCH_TOOLS = {
    "web_search",
    "web.run",
    "web_search_call",
    "websearch",
    "google_search",
    "google_web_search",
    "googlesearch",
    "web_search_tool",
    "web_fetch",
    "webfetch",
    "browse",
}


def extract_urls(text: str) -> list[str]:
    result = []
    seen = set()
    for match in URL_RE.finditer(text):
        url = match.group(0).rstrip(".,;:!?。，；！）")
        # Markdown's closing ')' is not part of the URL; keep balanced URL parentheses.
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        normalized = normalize_url(url)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(url)
    return result


def _walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _source_records(payload) -> list[dict]:
    records = []
    for node in _walk(payload):
        # Input URLs inside a search action are not necessarily returned sources.
        for key in ("url", "uri", "web_url"):
            if isinstance(node.get(key), str) and normalize_url(node[key]):
                title = node.get("title", node.get("name"))
                records.append(
                    {"url": node[key], "title": title if isinstance(title, str) else None}
                )
    return records


def _answer_sources(answer: str) -> list[dict]:
    records = []
    for url in extract_urls(answer):
        label = re.search(r"\[([^]\n]+)\]\(\s*<?" + re.escape(url), answer)
        records.append({"url": url, "title": label[1] if label else None})
    return records


def _sources(records: list[str | dict]) -> list[Source]:
    seen = {}
    result = []
    for record in records:
        url = record if isinstance(record, str) else record["url"]
        title = record.get("title") if isinstance(record, dict) else None
        normalized = normalize_url(url)
        if normalized and normalized not in seen:
            source = Source(url=url, title=title, visible_rank=len(result) + 1)
            seen[normalized] = source
            result.append(source)
        elif normalized and title and not seen[normalized].title:
            seen[normalized].title = title
    return result


def _searched(payload) -> bool | None:
    observed = None
    for node in _walk(payload):
        usage = node.get("server_tool_use")
        if isinstance(usage, dict) and isinstance(usage.get("web_search_requests"), int):
            if usage["web_search_requests"] > 0:
                observed = True
            elif observed is None:
                observed = False
        by_name = node.get("byName", node.get("by_name"))
        if isinstance(by_name, dict):
            for name, stats in by_name.items():
                if name.lower() in SEARCH_TOOLS and isinstance(stats, dict):
                    successes = stats.get("totalSuccess", stats.get("total_success"))
                    if isinstance(successes, int) and successes > 0:
                        observed = True
                    elif successes == 0 and observed is None:
                        observed = False
        kind = str(node.get("type", node.get("name", ""))).lower()
        tool = str(node.get("name", node.get("tool_name", ""))).lower()
        if kind in SEARCH_TOOLS or tool in SEARCH_TOOLS:
            # Seeing a successful tool call is evidence; a failed attempt is not a success.
            if node.get("status") not in {"failed", "error", "in_progress"} and not node.get(
                "is_error"
            ):
                observed = True
        if isinstance(node.get("searched"), bool) and observed is not True:
            observed = node["searched"]
    return observed


def _dedupe_queries(items: list[str]) -> list[str]:
    result = []
    seen = set()
    for item in items:
        cleaned = " ".join(str(item).split()).strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
    return result


def _search_queries_from_payload(payload) -> list[str]:
    collected: list[str] = []
    for node in _walk(payload):
        for key in ("webSearchQueries", "web_search_queries", "search_queries"):
            value = node.get(key)
            if isinstance(value, list):
                collected.extend(q for q in value if isinstance(q, str))
        kind = str(node.get("type", "")).lower()
        tool = str(node.get("name", node.get("tool_name", ""))).lower()
        if kind in SEARCH_TOOLS or tool in SEARCH_TOOLS:
            action = node.get("action")
            if isinstance(action, dict):
                if action.get("type") in {"find_in_page", "open_page"}:
                    continue
                if isinstance(action.get("queries"), list) and action["queries"]:
                    collected.extend(q for q in action["queries"] if isinstance(q, str))
                    continue
                if isinstance(action.get("query"), str) and action["query"].strip():
                    collected.append(action["query"])
                    continue
            for container in (node, node.get("input"), node.get("args"), node.get("arguments")):
                if not isinstance(container, dict):
                    continue
                if isinstance(container.get("queries"), list):
                    collected.extend(q for q in container["queries"] if isinstance(q, str))
                if isinstance(container.get("query"), str):
                    collected.append(container["query"])
    return _dedupe_queries(collected)


def extract_search_queries(output: str, parser: str) -> list[str]:
    """Extract search queries issued by the agent from raw runner stdout."""
    if not output.strip() or parser == "auto_markdown":
        return []
    if parser == "codex_jsonl":
        events = []
        for line in output.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                events.append(ev)
        return _search_queries_from_payload(events)
    try:
        payload = json.loads(output)
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    if parser == "strict_json":
        value = payload.get("search_queries")
        return (
            _dedupe_queries([q for q in value if isinstance(q, str)])
            if isinstance(value, list)
            else []
        )
    return _search_queries_from_payload(payload)


def parse_output(output: str, parser: str) -> RunnerResult:
    if not output.strip():
        raise RepoCiteError("Runner returned empty output")
    if parser == "strict_json":
        return RunnerResult.model_validate_json(output)
    if parser == "auto_markdown":
        # Text claims such as 'I searched' do not establish actual tool activity.
        return RunnerResult(answer=output, sources=_sources(_answer_sources(output)))
    if parser == "codex_jsonl":
        events = []
        for line in output.splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue  # Some CLI versions emit non-JSON banners alongside events.
        messages = []
        returned = []
        for event in events:
            if not isinstance(event, dict):
                continue
            item = event.get("item", {})
            if not isinstance(item, dict):
                continue
            if event.get("type") == "item.completed" and item.get("type") == "agent_message":
                messages.append(item.get("text", ""))
            elif event.get("type") in {"response.completed", "response.output_item.done"}:
                for node in _walk(event):
                    if node.get("type") == "output_text" and isinstance(node.get("text"), str):
                        messages.append(node["text"])
            if item.get("type") in {"web_search", "web_search_call"}:
                for key in ("results", "sources", "output"):
                    returned.extend(_source_records(item.get(key, [])))
            for node in _walk(event):
                if node.get("type") == "url_citation" and isinstance(node.get("url"), str):
                    returned.append(node["url"])
        if not messages:
            raise RepoCiteError("No final answer found in Codex JSONL")
        answer = messages[-1]
        return RunnerResult(
            answer=answer,
            searched=_searched(events),
            sources=_sources(returned + _answer_sources(answer)),
            search_queries=_search_queries_from_payload(events),
        )
    try:
        payload = json.loads(output)
    except ValueError as exc:
        raise RepoCiteError(f"Invalid {parser} response JSON") from exc
    if not isinstance(payload, dict):
        raise RepoCiteError(f"{parser} response must be an object")
    if parser == "claude_json":
        if payload.get("is_error"):
            raise RepoCiteError("Claude returned is_error=true")
        answer = payload.get("result", "")
    elif parser == "gemini_json":
        if payload.get("error"):
            raise RepoCiteError("Gemini returned an error")
        answer = payload.get("response", "")
    else:
        raise RepoCiteError(f"Unknown parser: {parser}")
    if not isinstance(answer, str) or not answer.strip():
        raise RepoCiteError(f"No final answer in {parser}")
    # Only collect designated output areas, never arbitrary prompt/metadata strings.
    urls = []
    for key in ("sources", "citations", "groundingMetadata", "grounding_metadata"):
        urls.extend(_source_records(payload.get(key, [])))
    return RunnerResult(
        answer=answer,
        searched=_searched(payload),
        sources=_sources(urls + _answer_sources(answer)),
        search_queries=_search_queries_from_payload(payload),
    )


def score(
    result: RunnerResult,
    repo_id: str,
    docs_url: str | None = None,
    *,
    project_name_ambiguous: bool = False,
    extra_sources: list[str] | None = None,
) -> dict:
    name = repo_id.split("/")[1]
    generic = (
        project_name_ambiguous
        or len(name) <= 3
        or name.lower()
        in {
            "requests",
            "rich",
            "click",
            "go",
            "python",
            "code",
            "search",
            "agent",
            "dataset",
        }
    )
    main = []
    related = []
    sources = []
    for source in result.sources:
        match = classify_url(source.url, repo_id, docs_url, extra_sources=extra_sources)
        if not match:
            continue
        entry = {
            **source.model_dump(),
            "url": match.url,
            "repo_id": match.repo_id,
            "page_type": match.page_type,
        }
        sources.append(entry)
        if match.page_type in {"repo_home", "repo_doc", "official_docs"}:
            main.append(entry)
        elif match.page_type == "official_source":
            # Extended surfaces stay outside primary repo metrics to preserve comparability.
            related.append({**entry, "surface_kind": surface_kind(match.url)})
        elif match.page_type == "repo_related":
            related.append(entry)
        # A generic third-party URL is not proof of a mention. It needs visible contextual evidence.
        elif match.page_type == "third_party_mention" and source.title:
            term = repo_id if generic else name
            if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", source.title, re.IGNORECASE):
                related.append(entry)
    cited = False
    for url in extract_urls(result.answer):
        match = classify_url(url, repo_id, docs_url, extra_sources=extra_sources)
        if match and match.page_type in {"repo_home", "repo_doc", "official_docs"}:
            cited = True
    # Do not let an URL alone count as a textual project mention.
    prose = URL_RE.sub("", result.answer)
    named = bool(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", prose, re.IGNORECASE))
    qualified = bool(re.search(rf"(?<!\w){re.escape(repo_id)}(?!\w)", prose, re.IGNORECASE))
    mentioned = named if not named or not generic or qualified or cited or main else None
    best = min(main, key=lambda item: item["visible_rank"]) if main else None
    return {
        "searched": result.searched,
        "target_in_sources": bool(main) if main or result.sources_complete else None,
        "best_visible_rank": best["visible_rank"] if best else None,
        "matched_page_type": best["page_type"] if best else None,
        "target_cited": cited,
        "project_mentioned": mentioned,
        "sources_returned_json": json.dumps(sources, ensure_ascii=False),
        "related_hits_json": json.dumps(related, ensure_ascii=False),
    }
