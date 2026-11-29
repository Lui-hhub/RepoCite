"""Basic Markdown structure and repository-relative link integrity checks.

This is deliberately a structural checker, not a Markdown renderer. It handles fenced
code, ATX/Setext headings, explicit HTML anchors, and inline/reference link destinations.
"""

from __future__ import annotations

import html
import re
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

from repocite.core.common import RepoCiteError

MARKDOWN_SUFFIXES = {".md", ".markdown", ".mdown"}


def prose(text: str) -> str:
    lines = []
    fence = None
    for line in text.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if match:
            marker, suffix = match.groups()
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not suffix.strip():
                fence = None
            lines.append("")
        else:
            lines.append(line if fence is None and not line.startswith(("    ", "\t")) else "")
    return "\n".join(lines)


class ExplicitAnchors(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.anchors: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list) -> None:
        attributes = dict(attrs)
        for key in ("id", "name" if tag == "a" else "id"):
            if attributes.get(key):
                self.anchors.add(attributes[key])


def anchors(text: str) -> set[str]:
    text = prose(text)
    parser = ExplicitAnchors()
    parser.feed(text)
    result = parser.anchors
    counts: Counter = Counter()
    previous = ""
    for line in text.splitlines():
        match = re.match(r"^ {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$", line)
        heading = match[1] if match else None
        if heading is None and re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", line) and previous:
            heading = previous
        previous = line.strip()
        if heading is None:
            continue
        heading = re.sub(r"!?\[([^]]+)\]\([^)]*\)", r"\1", heading)
        heading = re.sub(r"<[^>]+>", "", heading)
        heading = re.sub(r"(?<!\w)_([^_]+)_(?!\w)", r"\1", heading)
        heading = html.unescape(heading).lower()
        base = re.sub(r"[^\w\s-]", "", heading).replace(" ", "-")
        candidate = base if not counts[base] else f"{base}-{counts[base]}"
        while candidate in result:
            counts[base] += 1
            candidate = f"{base}-{counts[base]}"
        result.add(candidate)
        counts[base] += 1
    return result


def _destination(text: str, start: int) -> str | None:
    while start < len(text) and text[start].isspace():
        start += 1
    if start >= len(text):
        return None
    if text[start] == "<":
        end = text.find(">", start + 1)
        return text[start + 1 : end] if end >= 0 else None
    depth = 0
    end = start
    while end < len(text):
        char = text[end]
        if char == "\\" and end + 1 < len(text):
            end += 2
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if not depth:
                break
            depth -= 1
        elif char.isspace() and not depth:
            break
        end += 1
    return re.sub(r"\\([()\\])", r"\1", text[start:end])


def _reference_id(value: str) -> str:
    return " ".join(value.split()).casefold()


def references(text: str) -> dict[str, str]:
    result = {}
    text = prose(text)
    for match in re.finditer(r"(?m)^ {0,3}\[([^]]+)\]:[ \t]*", text):
        destination = _destination(text, match.end())
        if destination is not None:
            result[_reference_id(match[1])] = destination
    return result


def links(text: str, known_references: set[str] | None = None) -> set[str]:
    text = re.sub(r"(`+).*?\1", "", prose(text), flags=re.DOTALL)
    definitions = references(text)
    destinations = set()
    for match in re.finditer(r"\]\(", text):
        destination = _destination(text, match.end())
        if destination is not None:
            destinations.add(destination)
    for match in re.finditer(r"\[([^]\n]+)\](?:\[([^]\n]*)\])?", text):
        if text[match.end() :].startswith(("(", ":")):
            continue
        label = _reference_id(match[2] or match[1])
        if label in definitions:
            destinations.add(definitions[label])
        elif match[2] is not None or label in (known_references or set()):
            destinations.add("missing-reference:" + label)
    return destinations


def validate_documents(root: Path, originals: dict[str, str], replacements: dict[str, str]) -> None:
    root = root.resolve()
    old_docs = {(root / name).resolve(): text for name, text in originals.items()}
    new_docs = {
        **old_docs,
        **{(root / name).resolve(): text for name, text in replacements.items()},
    }

    def valid(name: str, link: str, documents: dict[Path, str]) -> bool:
        if link.startswith("missing-reference:"):
            return False
        try:
            parsed = urlsplit(link)
        except ValueError:
            return False
        if parsed.scheme or link.startswith("//"):
            return True
        target = (
            ((root / name).parent / unquote(parsed.path)).resolve() if parsed.path else root / name
        )
        if not target.is_relative_to(root) or (not target.exists() and target not in documents):
            return False
        if not parsed.fragment or target.suffix.lower() not in MARKDOWN_SUFFIXES:
            return True
        content = documents.get(target)
        if content is None:
            try:
                content = target.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                return False
        return unquote(parsed.fragment) in anchors(content)

    for name in dict.fromkeys([*originals.keys(), *replacements.keys()]):
        if Path(name).suffix.lower() not in MARKDOWN_SUFFIXES:
            continue
        original = originals.get(name, "")
        new = replacements.get(name, original)
        old_links = links(original) if name in originals else set()
        old_references = set(references(original)) if name in originals else set()
        for link in links(new, old_references):
            if valid(name, link, new_docs):
                continue
            if link in old_links and not valid(name, link, old_docs):
                continue  # Existing broken links are outside this proposal's change.
            raise RepoCiteError(
                f"{name}: broken relative link or reference after replacement: {link}"
            )
