"""Asynchronous background memory consolidation pipeline.

Decouples expensive memory extraction, PII redaction, and Vertex AI Memory Bank
writes from the interactive request path using ``asyncio.Queue`` and background
``asyncio.create_task()`` workers so UI responses never block.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from typing import Any

from app.memory.persistent_store import (
    PersistentExpenseRepository,
    get_expense_repository,
)
from app.observability.logging import StructuredAgentLogger, get_structured_logger
from app.observability.pii_redactor import PIIRedactor, get_pii_redactor
from app.observability.tracing import traced_span


@dataclass
class MemoryConsolidationJob:
    """Unit of work enqueued for non-blocking background memory consolidation."""

    user_id: str
    session_id: str
    events: list[dict[str, Any]]
    adk_callback_context: Any | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class AsyncMemoryConsolidator:
    """Non-blocking background worker for cross-session memory consolidation."""

    def __init__(
        self,
        repository: PersistentExpenseRepository | None = None,
        redactor: PIIRedactor | None = None,
        logger: StructuredAgentLogger | None = None,
        *,
        simulated_io_delay_s: float = 0.0,
    ) -> None:
        self._repository = repository
        self.redactor = redactor or get_pii_redactor()
        self.logger = logger or get_structured_logger("expense-sentinel-memory")
        self.simulated_io_delay_s = simulated_io_delay_s
        self._queue: asyncio.Queue[MemoryConsolidationJob] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self.processed_jobs: int = 0
        self.failed_jobs: int = 0

    @property
    def repository(self) -> PersistentExpenseRepository:
        return self._repository or get_expense_repository()

    def _ensure_worker(self) -> asyncio.Queue[MemoryConsolidationJob]:
        loop = asyncio.get_running_loop()
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=256)
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = loop.create_task(
                self._worker_loop(),
                name="async-memory-consolidator-worker",
            )
        return self._queue

    def enqueue_non_blocking(self, job: MemoryConsolidationJob) -> bool:
        """Schedule memory consolidation asynchronously without awaiting I/O.

        Returns immediately so the agent response / UI thread is never blocked.
        """
        queue = self._ensure_worker()
        try:
            queue.put_nowait(job)
            self.logger.info(
                "memory_consolidation_enqueued",
                f"Enqueued async memory consolidation for session {job.session_id}",
                session_id=job.session_id,
                user_id=job.user_id,
                event_count=len(job.events),
            )
            return True
        except asyncio.QueueFull:
            self.logger.warning(
                "memory_consolidation_queue_full",
                "Dropped memory consolidation job because background queue is full.",
                session_id=job.session_id,
            )
            return False

    async def _worker_loop(self) -> None:
        assert self._queue is not None
        while True:
            job = await self._queue.get()
            try:
                await self._process_job(job)
                self.processed_jobs += 1
            except Exception as exc:
                self.failed_jobs += 1
                self.logger.error(
                    "memory_consolidation_failed",
                    f"Async memory consolidation error: {exc}",
                    session_id=job.session_id,
                    user_id=job.user_id,
                )
            finally:
                self._queue.task_done()

    async def _process_job(self, job: MemoryConsolidationJob) -> None:
        with traced_span(
            "memory.async_consolidate",
            {
                "session_id": job.session_id,
                "user_id": job.user_id,
                "events_count": len(job.events),
            },
        ):
            if self.simulated_io_delay_s > 0:
                await asyncio.sleep(self.simulated_io_delay_s)

            # 1. Extract and PII-scrub structured facts before writing to storage
            facts = self._extract_durable_facts(job)
            for topic, fact in facts:
                safe_fact = self.redactor.redact_text(fact)
                mem_id = hashlib.sha256(
                    f"{job.user_id}:{topic}:{safe_fact}".encode("utf-8")
                ).hexdigest()[:20]
                self.repository.save_memory(
                    memory_id=f"mem-{mem_id}",
                    user_id=job.user_id,
                    topic=topic,
                    fact=safe_fact,
                    source_session_id=job.session_id,
                )

            # 2. Forward to Vertex AI Memory Bank when an ADK callback context is available
            if job.adk_callback_context is not None:
                add_fn = getattr(
                    job.adk_callback_context, "add_session_to_memory", None
                )
                if callable(add_fn):
                    await add_fn()

            self.logger.info(
                "memory_consolidation_completed",
                f"Consolidated {len(facts)} scrubbed memories for {job.user_id}",
                session_id=job.session_id,
                user_id=job.user_id,
                facts_extracted=len(facts),
            )

    def _extract_durable_facts(
        self, job: MemoryConsolidationJob
    ) -> list[tuple[str, str]]:
        """Distill durable cross-session facts (preferences, spend patterns, exceptions)."""
        facts: list[tuple[str, str]] = []
        for event in job.events:
            content = str(event.get("content", "")).strip()
            if not content:
                continue
            safe_content = self.redactor.redact_text(content)
            lower = safe_content.lower()

            if any(
                kw in lower
                for kw in ("department", "cost center", "prefer", "home city", "usually")
            ):
                facts.append(("USER_PREFERENCES", safe_content[:240]))
            elif any(
                kw in lower
                for kw in ("escalate", "violation", "pending_human_approval", "duplicate")
            ):
                facts.append(("EXPENSE_POLICY_EXCEPTIONS", safe_content[:240]))
            elif any(
                kw in lower
                for kw in ("auto_approved", "approved_by_human", "claim")
            ):
                facts.append(("KEY_CONVERSATION_DETAILS", safe_content[:240]))
        return facts[:5]

    async def flush(self, timeout: float = 5.0) -> None:
        """Wait for all enqueued background consolidation jobs to finish."""
        if self._queue is not None:
            await asyncio.wait_for(self._queue.join(), timeout=timeout)

    async def shutdown(self) -> None:
        """Gracefully cancel the background worker task."""
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        self._worker_task = None
        self._queue = None


_DEFAULT_CONSOLIDATOR = AsyncMemoryConsolidator()


def get_memory_consolidator() -> AsyncMemoryConsolidator:
    """Return process-wide singleton ``AsyncMemoryConsolidator``."""
    return _DEFAULT_CONSOLIDATOR


async def schedule_async_memory_consolidation(callback_context: Any) -> None:
    """ADK ``after_agent_callback`` scheduling non-blocking memory consolidation.

    Returns ``None`` immediately so the ADK runner emits the final response to
    the user without waiting on memory consolidation or Memory Bank network I/O.
    """
    session = getattr(callback_context, "session", None)
    session_id = getattr(session, "id", "unknown-session")
    user_id = getattr(session, "user_id", "unknown-user")

    extracted_events: list[dict[str, Any]] = []
    for ev in getattr(session, "events", [])[-6:]:
        content = getattr(ev, "content", None)
        parts = getattr(content, "parts", None) or []
        text = " ".join(
            getattr(p, "text", "") or "" for p in parts
        ).strip()
        if text:
            extracted_events.append(
                {
                    "role": getattr(content, "role", "model"),
                    "content": text,
                }
            )

    job = MemoryConsolidationJob(
        user_id=user_id,
        session_id=session_id,
        events=extracted_events,
        adk_callback_context=callback_context,
    )
    get_memory_consolidator().enqueue_non_blocking(job)
    return None
