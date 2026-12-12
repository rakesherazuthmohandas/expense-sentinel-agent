"""Observability package: PII redaction, structured JSON logging, OTel tracing, and Intent/Outcome capture."""

from .logging import (
    StructuredAgentLogger,
    StructuredJsonFormatter,
    configure_structured_logging,
    get_structured_logger,
)
from .pii_redactor import PIIRedactor, RedactionSummary, get_pii_redactor
from .plugin import (
    IntentOutcomeObservabilityPlugin,
    IntentOutcomeRecord,
    IntentOutcomeTracker,
    get_intent_outcome_tracker,
)
from .tracing import (
    RecordedSpan,
    clear_recorded_spans,
    get_current_trace_context,
    get_recorded_spans,
    setup_distributed_tracing,
    traced_span,
)

__all__ = [
    "IntentOutcomeObservabilityPlugin",
    "IntentOutcomeRecord",
    "IntentOutcomeTracker",
    "PIIRedactor",
    "RecordedSpan",
    "RedactionSummary",
    "StructuredAgentLogger",
    "StructuredJsonFormatter",
    "clear_recorded_spans",
    "configure_structured_logging",
    "get_current_trace_context",
    "get_intent_outcome_tracker",
    "get_pii_redactor",
    "get_recorded_spans",
    "get_structured_logger",
    "setup_distributed_tracing",
    "traced_span",
]
