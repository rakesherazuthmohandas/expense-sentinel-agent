"""History compaction and context caching builders for ADK and local execution.

Prevents context-window bloat across long multi-turn audit sessions via:
1. Official ADK ``EventsCompactionConfig`` with ``LlmEventSummarizer`` (Flash tier)
   and ``ContextCacheConfig`` on the ADK ``App``.
2. ``SlidingWindowTokenCompactor`` for deterministic, PII-redacted token-budget
   sliding-window compaction and rolling summarization.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.config import AppSettings, get_settings
from app.observability.pii_redactor import PIIRedactor, get_pii_redactor


@dataclass
class CompactionResult:
    """Result of evaluating and compacting a conversation history buffer."""

    compacted_messages: list[dict[str, Any]]
    summary: str
    was_compacted: bool
    tokens_before: int
    tokens_after: int
    events_compacted_count: int = 0
    retained_recent_count: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


def estimate_token_count(text: str) -> int:
    """Fast heuristic token estimator (~4 chars per token for English/JSON)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


class SlidingWindowTokenCompactor:
    """Token-budget history compactor combining sliding window + rolling summary.

    Preserves the newest ``retention_window`` events verbatim while summarizing
    older turns into a compact, PII-redacted digest whenever estimated prompt
    tokens exceed ``token_threshold``.
    """

    def __init__(
        self,
        *,
        token_threshold: int = 24000,
        retention_window: int = 6,
        overlap_size: int = 1,
        redactor: PIIRedactor | None = None,
    ) -> None:
        self.token_threshold = token_threshold
        self.retention_window = max(1, retention_window)
        self.overlap_size = max(0, min(overlap_size, self.retention_window - 1))
        self.redactor = redactor or get_pii_redactor()

    def estimate_messages_tokens(self, messages: list[dict[str, Any]]) -> int:
        return sum(
            estimate_token_count(str(m.get("content", ""))) + 8
            for m in messages
        )

    def compact(
        self,
        messages: list[dict[str, Any]],
        *,
        existing_summary: str = "",
    ) -> CompactionResult:
        """Compact older conversation turns when token usage crosses threshold."""
        tokens_before = self.estimate_messages_tokens(messages)
        if existing_summary:
            tokens_before += estimate_token_count(existing_summary)

        if (
            tokens_before <= self.token_threshold
            or len(messages) <= self.retention_window
        ):
            return CompactionResult(
                compacted_messages=list(messages),
                summary=existing_summary,
                was_compacted=False,
                tokens_before=tokens_before,
                tokens_after=tokens_before,
                events_compacted_count=0,
                retained_recent_count=len(messages),
            )

        cutoff = max(1, len(messages) - self.retention_window)
        to_summarize = messages[:cutoff]
        retained = messages[max(0, cutoff - self.overlap_size) :]

        digest_lines: list[str] = []
        if existing_summary:
            digest_lines.append(self.redactor.redact_text(existing_summary))

        for msg in to_summarize:
            role = str(msg.get("role", "unknown")).upper()
            raw_content = str(msg.get("content", "")).strip().replace("\n", " ")
            safe_content = self.redactor.redact_text(raw_content)
            snippet = (
                safe_content[:140] + "..."
                if len(safe_content) > 140
                else safe_content
            )
            digest_lines.append(f"[{role}] {snippet}")

        merged_summary = " | ".join(digest_lines)
        # Enforce hard cap on rolling summary so summary itself never bloats context
        max_summary_chars = max(400, self.token_threshold // 2)
        if len(merged_summary) > max_summary_chars:
            merged_summary = (
                "... " + merged_summary[-(max_summary_chars - 4) :]
            )

        compacted_messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": f"COMPACTED_SESSION_SUMMARY: {merged_summary}",
                "compacted": True,
            },
            *retained,
        ]
        tokens_after = self.estimate_messages_tokens(compacted_messages)

        return CompactionResult(
            compacted_messages=compacted_messages,
            summary=merged_summary,
            was_compacted=True,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            events_compacted_count=len(to_summarize),
            retained_recent_count=len(retained),
            metadata={
                "token_threshold": self.token_threshold,
                "tokens_saved": max(0, tokens_before - tokens_after),
                "compression_ratio": round(
                    tokens_after / max(1, tokens_before), 3
                ),
            },
        )


def build_adk_compaction_config(settings: AppSettings | None = None):
    """Build official ADK ``EventsCompactionConfig`` using Flash summarizer."""
    cfg = settings or get_settings()
    from google.adk.apps.app import EventsCompactionConfig  # type: ignore[import-untyped]
    from google.adk.apps.llm_event_summarizer import LlmEventSummarizer  # type: ignore[import-untyped]
    from google.adk.models import Gemini  # type: ignore[import-untyped]

    return EventsCompactionConfig(
        compaction_interval=5,
        overlap_size=2,
        token_threshold=cfg.compaction_token_threshold,
        event_retention_size=cfg.compaction_event_retention_size,
        summarizer=LlmEventSummarizer(llm=Gemini(model=cfg.fast_model)),
    )


def build_adk_context_cache_config(settings: AppSettings | None = None):
    """Build official ADK ``ContextCacheConfig`` for prompt/policy caching."""
    cfg = settings or get_settings()
    from google.adk.agents.context_cache_config import ContextCacheConfig  # type: ignore[import-untyped]

    return ContextCacheConfig(
        min_tokens=cfg.context_cache_min_tokens,
        ttl_seconds=cfg.context_cache_ttl_seconds,
        cache_intervals=10,
    )
