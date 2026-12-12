"""Intent vs. Outcome capture plugin for ADK and local execution.

Explicitly logs BOTH:
1. **INTENT** before every agent/tool execution (intended action, redacted args,
   stated goal, trace_id, action_id).
2. **OUTCOME** after execution completes or fails (matching action_id, actual
   status, latency, redacted output summary, intent-to-outcome match verdict).
"""

from __future__ import annotations

import datetime as dt
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.observability.logging import StructuredAgentLogger, get_structured_logger
from app.observability.pii_redactor import PIIRedactor, get_pii_redactor
from app.observability.tracing import get_current_trace_context

try:
    from google.adk.plugins.base_plugin import BasePlugin  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - lightweight fallback when ADK isn't installed locally

    class BasePlugin:  # type: ignore[no-redef]
        def __init__(self, name: str = "plugin") -> None:
            self.name = name


@dataclass
class IntentOutcomeRecord:
    """Paired intent-before and outcome-after audit trail record."""

    action_id: str
    trace_id: str
    span_id: str
    session_id: str
    actor: str
    action_type: str
    action_name: str
    intent_timestamp: str
    intended_goal: str
    redacted_inputs: dict[str, Any]
    outcome_timestamp: str | None = None
    outcome_status: str = "in_progress"
    duration_ms: float | None = None
    redacted_outcome: dict[str, Any] = field(default_factory=dict)
    matched_intent: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "session_id": self.session_id,
            "actor": self.actor,
            "action_type": self.action_type,
            "action_name": self.action_name,
            "intent_timestamp": self.intent_timestamp,
            "intended_goal": self.intended_goal,
            "redacted_inputs": self.redacted_inputs,
            "outcome_timestamp": self.outcome_timestamp,
            "outcome_status": self.outcome_status,
            "duration_ms": (
                round(self.duration_ms, 2)
                if self.duration_ms is not None
                else None
            ),
            "redacted_outcome": self.redacted_outcome,
            "matched_intent": self.matched_intent,
        }


class IntentOutcomeTracker:
    """Records correlated Intent (pre-execution) and Outcome (post-execution) logs."""

    def __init__(
        self,
        logger: StructuredAgentLogger | None = None,
        redactor: PIIRedactor | None = None,
    ) -> None:
        self.logger = logger or get_structured_logger("expense-sentinel-audit")
        self.redactor = redactor or get_pii_redactor()
        self._in_flight: dict[str, tuple[IntentOutcomeRecord, float]] = {}
        self._completed: list[IntentOutcomeRecord] = []

    def record_intent(
        self,
        *,
        session_id: str,
        actor: str,
        action_type: str,
        action_name: str,
        intended_goal: str,
        inputs: dict[str, Any] | None = None,
    ) -> str:
        """Emit structured INTENT log prior to executing an agent or tool."""
        action_id = f"act-{uuid.uuid4().hex[:12]}"
        trace_ctx = get_current_trace_context()
        safe_inputs = self.redactor.redact_payload(inputs or {})
        safe_goal = self.redactor.redact_text(intended_goal)

        record = IntentOutcomeRecord(
            action_id=action_id,
            trace_id=trace_ctx["trace_id"],
            span_id=trace_ctx["span_id"],
            session_id=session_id,
            actor=actor,
            action_type=action_type,
            action_name=action_name,
            intent_timestamp=dt.datetime.now(dt.timezone.utc).isoformat(),
            intended_goal=safe_goal,
            redacted_inputs=safe_inputs,
        )
        self._in_flight[action_id] = (record, time.perf_counter())

        self.logger.info(
            "agent_intent",
            f"INTENT [{action_type}] {actor} -> {action_name}: {safe_goal}",
            phase="intent",
            action_id=action_id,
            session_id=session_id,
            actor=actor,
            action_type=action_type,
            action_name=action_name,
            intended_goal=safe_goal,
            inputs=safe_inputs,
        )
        return action_id

    def record_outcome(
        self,
        action_id: str,
        *,
        status: str,
        outcome: dict[str, Any] | None = None,
        matched_intent: bool = True,
    ) -> IntentOutcomeRecord | None:
        """Emit correlated structured OUTCOME log after execution completes."""
        entry = self._in_flight.pop(action_id, None)
        if entry is None:
            return None

        record, started_at = entry
        duration_ms = (time.perf_counter() - started_at) * 1000.0
        safe_outcome = self.redactor.redact_payload(outcome or {})

        record.outcome_timestamp = dt.datetime.now(dt.timezone.utc).isoformat()
        record.outcome_status = status
        record.duration_ms = duration_ms
        record.redacted_outcome = safe_outcome
        record.matched_intent = matched_intent
        self._completed.append(record)
        if len(self._completed) > 500:
            del self._completed[: len(self._completed) - 500]

        severity = "INFO" if status in {"success", "pending_human_approval"} else "WARNING"
        self.logger.log_event(
            severity,
            "agent_outcome",
            f"OUTCOME [{record.action_type}] {record.actor} -> {record.action_name}: {status} ({duration_ms:.1f}ms)",
            phase="outcome",
            action_id=action_id,
            session_id=record.session_id,
            actor=record.actor,
            action_type=record.action_type,
            action_name=record.action_name,
            status=status,
            duration_ms=round(duration_ms, 2),
            matched_intent=matched_intent,
            outcome=safe_outcome,
        )
        return record

    def get_records(self, session_id: str | None = None) -> list[dict[str, Any]]:
        """Return completed intent-vs-outcome audit records."""
        items = self._completed
        if session_id:
            items = [r for r in items if r.session_id == session_id]
        return [r.to_dict() for r in items]

    def clear(self) -> None:
        self._in_flight.clear()
        self._completed.clear()


_DEFAULT_TRACKER = IntentOutcomeTracker()


def get_intent_outcome_tracker() -> IntentOutcomeTracker:
    """Return process-wide Intent-vs-Outcome tracker singleton."""
    return _DEFAULT_TRACKER


class IntentOutcomeObservabilityPlugin(BasePlugin):
    """ADK Runner-wide BasePlugin capturing Intent vs. Outcome for all agents/tools."""

    def __init__(self, tracker: IntentOutcomeTracker | None = None) -> None:
        super().__init__(name="intent_outcome_observability_plugin")
        self.tracker = tracker or get_intent_outcome_tracker()

    async def before_agent_callback(
        self,
        *,
        agent: Any,
        callback_context: Any,
    ) -> None:
        session_id = getattr(
            getattr(callback_context, "session", None), "id", "unknown"
        )
        agent_name = getattr(agent, "name", "unknown_agent")
        action_id = self.tracker.record_intent(
            session_id=session_id,
            actor=agent_name,
            action_type="agent_invocation",
            action_name=agent_name,
            intended_goal=f"Execute specialist agent '{agent_name}'",
            inputs={"state_keys": sorted(list(callback_context.state.keys()))},
        )
        callback_context.state[f"temp:intent_agent_{agent_name}"] = action_id
        return None

    async def after_agent_callback(
        self,
        *,
        agent: Any,
        callback_context: Any,
    ) -> None:
        agent_name = getattr(agent, "name", "unknown_agent")
        action_id = callback_context.state.get(f"temp:intent_agent_{agent_name}")
        if action_id:
            self.tracker.record_outcome(
                action_id,
                status="success",
                outcome={"agent_completed": agent_name},
                matched_intent=True,
            )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: Any,
        tool_args: dict[str, Any],
        tool_context: Any,
    ) -> dict[str, Any] | None:
        session_id = getattr(
            getattr(tool_context, "session", None), "id", "unknown"
        )
        tool_name = getattr(tool, "name", str(tool))
        actor = getattr(tool_context, "agent_name", "adk_agent")
        action_id = self.tracker.record_intent(
            session_id=session_id,
            actor=actor,
            action_type="tool_call",
            action_name=tool_name,
            intended_goal=f"Invoke tool '{tool_name}' with validated schema arguments",
            inputs=tool_args,
        )
        tool_context.state[f"temp:intent_tool_{tool_name}"] = action_id
        return None

    async def after_tool_callback(
        self,
        *,
        tool: Any,
        tool_args: dict[str, Any],
        tool_context: Any,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        tool_name = getattr(tool, "name", str(tool))
        action_id = tool_context.state.get(f"temp:intent_tool_{tool_name}")
        if action_id:
            status = "success"
            if isinstance(result, dict):
                raw_status = str(result.get("status", "success"))
                if raw_status in {
                    "error",
                    "blocked",
                    "pending_human_approval",
                }:
                    status = raw_status
            self.tracker.record_outcome(
                action_id,
                status=status,
                outcome=result if isinstance(result, dict) else {"value": result},
                matched_intent=(status != "error"),
            )
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: Any,
        tool_args: dict[str, Any],
        tool_context: Any,
        error: Exception,
    ) -> dict[str, Any] | None:
        tool_name = getattr(tool, "name", str(tool))
        action_id = tool_context.state.get(f"temp:intent_tool_{tool_name}")
        if action_id:
            self.tracker.record_outcome(
                action_id,
                status="error",
                outcome={"error_type": type(error).__name__, "error": str(error)},
                matched_intent=False,
            )
        return None
