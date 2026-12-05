from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class Fact(Contract):
    fact_id: str = Field(min_length=1)
    category: str = "capability"
    statement: str = Field(min_length=1)
    status: Literal["known", "unknown"] = "known"
    file: str | None = None
    quote: str | None = None

    @model_validator(mode="after")
    def evidence(self) -> Fact:
        if self.status == "known" and (not self.file or not self.quote or not self.quote.strip()):
            raise ValueError("Known facts require file and nonempty quote")
        return self


class Facts(Contract):
    facts: list[Fact] = Field(min_length=1)


class Query(Contract):
    query_id: str = Field(min_length=1)
    intent_id: str = Field(min_length=1)
    intent_label: str = Field(min_length=1)
    query_text: str = Field(min_length=1, max_length=200)
    is_representative: bool = False
    query_type: Literal["tool_discovery", "alternative_comparison", "problem_solution"] | None = (
        None
    )
    language: str | None = None
    difficulty: Literal["broad", "niche", "long_tail"] | None = None


class Queries(Contract):
    queries: list[Query] = Field(min_length=1)


class DocEdit(Contract):
    action: Literal["edit", "create"] = "edit"
    file: str
    old_text: str = ""
    new_text: str
    intent_ids: list[str] = Field(min_length=1)
    query_ids: list[str] = Field(min_length=1)
    fact_ids: list[str] = Field(min_length=1)
    reference_repos: list[str] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    gap_type: Literal["recall_gap", "citation_gap", "both"] | None = None
    missing_terms: list[str] = Field(default_factory=list)
    alternatives_rejected: str | None = None

    @model_validator(mode="after")
    def valid_action(self) -> DocEdit:
        if self.action == "edit" and not self.old_text:
            raise ValueError("action='edit' requires nonempty old_text")
        if self.action == "create":
            if self.old_text:
                raise ValueError("action='create' requires empty old_text")
            if not self.new_text.strip():
                raise ValueError("action='create' requires nonempty new_text")
        return self


class MetadataSuggestion(Contract):
    field: Literal["description", "topics"]
    value: str | list[str]
    fact_ids: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def correct_type(self) -> MetadataSuggestion:
        if self.field == "description":
            if not isinstance(self.value, str) or not self.value.strip() or len(self.value) > 350:
                raise ValueError("description must be a nonempty string of at most 350 characters")
        elif not isinstance(self.value, list) or not 1 <= len(self.value) <= 20:
            raise ValueError("topics must contain 1–20 strings")
        else:
            import re

            if any(not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,49}", t) for t in self.value):
                raise ValueError("Invalid GitHub topic")
        return self


class SourceSuggestion(Contract):
    kind: Literal[
        "pypi",
        "npm",
        "crates",
        "github_pages",
        "skill_registry",
        "github_release",
        "other",
    ]
    name: str = Field(min_length=1)
    target_url: str | None = None
    fact_ids: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)
    checklist: list[str] = Field(default_factory=list)

    @field_validator("target_url")
    @classmethod
    def valid_target_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from repocite.core.url_matcher import normalize_url

        if not normalize_url(value):
            raise ValueError("target_url must be an absolute HTTP(S) URL")
        return value


class DistributionDraft(Contract):
    target_repo: str = Field(min_length=1)
    entry_text: str = Field(min_length=1, max_length=300)
    fact_ids: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)


class Proposal(Contract):
    change_id: str
    base_commit: str
    hypothesis: str = Field(min_length=1)
    status: Literal["proposed", "no_actionable_gap"] = "proposed"
    doc_edits: list[DocEdit] = Field(default_factory=list)
    metadata_suggestions: list[MetadataSuggestion] = Field(default_factory=list)
    source_suggestions: list[SourceSuggestion] = Field(default_factory=list)
    distribution_drafts: list[DistributionDraft] = Field(default_factory=list)

    @model_validator(mode="after")
    def actionable(self) -> Proposal:
        has_edits = bool(
            self.doc_edits
            or self.metadata_suggestions
            or self.source_suggestions
            or self.distribution_drafts
        )
        if (self.status == "no_actionable_gap") == has_edits:
            raise ValueError("Use no_actionable_gap only when there are no edits or suggestions")
        return self


class Source(Contract):
    url: str
    visible_rank: int = Field(ge=1)
    title: str | None = None

    @field_validator("url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        from repocite.core.url_matcher import normalize_url

        if not normalize_url(value):
            raise ValueError("Source must be an absolute HTTP(S) URL")
        return value


class RunnerResult(Contract):
    answer: str = Field(min_length=1)
    searched: bool | None = Field(default=None, strict=True)
    sources: list[Source] = Field(default_factory=list)
    sources_complete: bool = Field(default=True, strict=True)
    search_queries: list[str] = Field(default_factory=list)

    @field_validator("sources", mode="before")
    @classmethod
    def source_strings(cls, value: list) -> list:
        return [
            {"url": s, "visible_rank": i + 1} if isinstance(s, str) else s
            for i, s in enumerate(value)
        ]


class ManualResult(Contract):
    call_id: str
    query_text: str
    result: RunnerResult
    raw_output: str
    duration_ms: int = Field(default=0, ge=0)


class ManualImport(Contract):
    batch_id: str
    results: list[ManualResult] = Field(min_length=1)


class RunnerConfig(Contract):
    kind: Literal["cli", "manual"] = "cli"
    command: list[str] = Field(default_factory=list)
    parser: Literal["codex_jsonl", "claude_json", "gemini_json", "auto_markdown", "strict_json"] = (
        "auto_markdown"
    )
    timeout_seconds: int = Field(default=120, ge=1, le=3600)
    concurrency: int = Field(default=5, ge=1, le=32)
    pass_env: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def command_required(self) -> RunnerConfig:
        if self.kind == "cli" and not self.command:
            raise ValueError("CLI runner requires a command array")
        return self
