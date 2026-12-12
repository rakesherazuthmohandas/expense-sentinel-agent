"""Structured JSON logging compatible with Google Cloud Logging and OpenTelemetry.

Features:
- Emits single-line structured JSON objects with Cloud Logging fields
  (``severity``, ``timestamp``, ``message``, ``logging.googleapis.com/trace``).
- Automatically correlates active OpenTelemetry ``trace_id`` and ``span_id``.
- Actively scrubs PII via ``PIIRedactor`` before any log record is emitted.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import sys
from typing import Any

from app.observability.pii_redactor import PIIRedactor, get_pii_redactor
from app.observability.tracing import get_current_trace_context


class StructuredJsonFormatter(logging.Formatter):
    """Formats Python log records as Cloud Logging-compatible redacted JSON."""

    def __init__(
        self,
        service_name: str = "expense-sentinel-agent",
        redactor: PIIRedactor | None = None,
    ) -> None:
        super().__init__()
        self.service_name = service_name
        self.redactor = redactor or get_pii_redactor()

    def format(self, record: logging.LogRecord) -> str:
        trace_ctx = get_current_trace_context()
        raw_message = record.getMessage()
        redacted_message = self.redactor.redact_text(raw_message)

        structured_extra: dict[str, Any] = {}
        raw_extra = getattr(record, "structured_data", None)
        if isinstance(raw_extra, dict):
            structured_extra = self.redactor.redact_payload(raw_extra)

        log_entry: dict[str, Any] = {
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            "severity": record.levelname,
            "service": self.service_name,
            "logger": record.name,
            "message": redacted_message,
            "trace_id": structured_extra.pop("trace_id", None)
            or trace_ctx["trace_id"],
            "span_id": structured_extra.pop("span_id", None)
            or trace_ctx["span_id"],
        }

        project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
        if project_id and log_entry["trace_id"]:
            log_entry["logging.googleapis.com/trace"] = (
                f"projects/{project_id}/traces/{log_entry['trace_id']}"
            )
            if log_entry["span_id"]:
                log_entry["logging.googleapis.com/spanId"] = log_entry["span_id"]

        if structured_extra:
            log_entry["metadata"] = structured_extra

        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            log_entry["exception"] = self.redactor.redact_text(exc_text)

        return json.dumps(log_entry, default=str, ensure_ascii=False)


class StructuredAgentLogger:
    """Convenience wrapper emitting structured JSON events with PII scrubbing."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger

    def log_event(
        self,
        level: str,
        event_type: str,
        message: str,
        **metadata: Any,
    ) -> None:
        numeric_level = getattr(logging, level.upper(), logging.INFO)
        payload = {"event_type": event_type, **metadata}
        self._logger.log(
            numeric_level,
            message,
            extra={"structured_data": payload},
        )

    def info(self, event_type: str, message: str, **metadata: Any) -> None:
        self.log_event("INFO", event_type, message, **metadata)

    def warning(self, event_type: str, message: str, **metadata: Any) -> None:
        self.log_event("WARNING", event_type, message, **metadata)

    def error(self, event_type: str, message: str, **metadata: Any) -> None:
        self.log_event("ERROR", event_type, message, **metadata)


def configure_structured_logging(
    service_name: str = "expense-sentinel-agent",
    level: str | None = None,
    stream: Any | None = None,
    redactor: PIIRedactor | None = None,
) -> logging.Logger:
    """Configure a structured JSON logger with active PII scrubbing."""
    log_level_name = (level or os.environ.get("LOG_LEVEL", "INFO")).upper()
    logger = logging.getLogger(service_name)
    logger.setLevel(getattr(logging, log_level_name, logging.INFO))
    logger.propagate = False

    if not logger.handlers or stream is not None:
        if stream is not None:
            logger.handlers.clear()
        handler = logging.StreamHandler(stream or sys.stdout)
        handler.setFormatter(
            StructuredJsonFormatter(
                service_name=service_name,
                redactor=redactor,
            )
        )
        logger.addHandler(handler)
    return logger


def get_structured_logger(
    name: str = "expense-sentinel-agent",
    *,
    stream: Any | None = None,
    redactor: PIIRedactor | None = None,
) -> StructuredAgentLogger:
    """Return a configured ``StructuredAgentLogger`` for the given subsystem."""
    base = configure_structured_logging(
        service_name=name,
        stream=stream,
        redactor=redactor,
    )
    return StructuredAgentLogger(base)
