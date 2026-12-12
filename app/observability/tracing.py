"""OpenTelemetry distributed tracing with Cloud Trace export and span capture.

Links every stage of an expense request from HTTP/Pub/Sub ingestion through
orchestration, parallel sub-agents, LLM invocations, tool calls, and async
memory consolidation under a unified W3C Trace Context (``trace_id`` / ``span_id``).
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import os
import secrets
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from opentelemetry import trace as otel_trace
from opentelemetry.trace import StatusCode

from app.observability.pii_redactor import get_pii_redactor


@dataclass
class RecordedSpan:
    """Serializable span snapshot used for live UI inspection and unit tests."""

    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    start_time: str
    end_time: str | None = None
    duration_ms: float = 0.0
    status: str = "OK"
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "name": self.name,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "duration_ms": round(self.duration_ms, 2),
            "status": self.status,
            "attributes": self.attributes,
        }


_CURRENT_TRACE_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "expense_sentinel_trace_id", default=""
)
_CURRENT_SPAN_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "expense_sentinel_span_id", default=""
)
_SPAN_BUFFER: list[RecordedSpan] = []
_MAX_SPAN_BUFFER = 500
_TRACING_INITIALIZED = False


def setup_distributed_tracing(
    service_name: str = "expense-sentinel-agent",
    *,
    enable_cloud_trace: bool | None = None,
) -> otel_trace.Tracer:
    """Initialize OpenTelemetry TracerProvider with Cloud Trace / OTLP exporter.

    Automatically binds ``CloudTraceSpanExporter`` when running on Google Cloud
    with ``ENABLE_OTEL_CLOUD_TRACE=true``, or OTLP when ``OTEL_EXPORTER_OTLP_ENDPOINT``
    is configured, while gracefully remaining functional in minimal local setups.
    """
    global _TRACING_INITIALIZED

    if not _TRACING_INITIALIZED:
        use_cloud_trace = (
            enable_cloud_trace
            if enable_cloud_trace is not None
            else os.environ.get("ENABLE_OTEL_CLOUD_TRACE", "false").lower()
            == "true"
        )
        try:
            from opentelemetry.sdk.resources import Resource  # type: ignore[import-untyped]
            from opentelemetry.sdk.trace import TracerProvider  # type: ignore[import-untyped]
            from opentelemetry.sdk.trace.export import (  # type: ignore[import-untyped]
                BatchSpanProcessor,
            )

            resource = Resource.create(
                {
                    "service.name": service_name,
                    "service.version": os.environ.get("AGENT_VERSION", "1.0.0"),
                    "deployment.environment": os.environ.get(
                        "ENVIRONMENT", "local"
                    ),
                }
            )
            provider = TracerProvider(resource=resource)

            if use_cloud_trace:
                try:
                    from opentelemetry.exporter.cloud_trace import (  # type: ignore[import-untyped]
                        CloudTraceSpanExporter,
                    )

                    provider.add_span_processor(
                        BatchSpanProcessor(CloudTraceSpanExporter())
                    )
                except ImportError:
                    pass

            if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
                try:
                    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # type: ignore[import-untyped]
                        OTLPSpanExporter,
                    )

                    provider.add_span_processor(
                        BatchSpanProcessor(OTLPSpanExporter())
                    )
                except ImportError:
                    pass

            otel_trace.set_tracer_provider(provider)
        except ImportError:
            # opentelemetry-api is always present; SDK exporters activate when installed.
            pass
        _TRACING_INITIALIZED = True

    return otel_trace.get_tracer(service_name)


def get_current_trace_context() -> dict[str, str]:
    """Return active W3C ``trace_id`` and ``span_id`` (from OTel or contextvars)."""
    otel_span = otel_trace.get_current_span()
    span_ctx = otel_span.get_span_context() if otel_span else None
    if span_ctx and span_ctx.is_valid:
        return {
            "trace_id": f"{span_ctx.trace_id:032x}",
            "span_id": f"{span_ctx.span_id:016x}",
        }
    return {
        "trace_id": _CURRENT_TRACE_ID.get(),
        "span_id": _CURRENT_SPAN_ID.get(),
    }


def get_recorded_spans(trace_id: str | None = None) -> list[dict[str, Any]]:
    """Return recently recorded spans (optionally filtered by ``trace_id``)."""
    spans = _SPAN_BUFFER
    if trace_id:
        spans = [s for s in spans if s.trace_id == trace_id]
    return [s.to_dict() for s in spans]


def clear_recorded_spans() -> None:
    """Clear the in-memory span ring buffer (useful in tests)."""
    _SPAN_BUFFER.clear()


@contextlib.contextmanager
def traced_span(
    name: str,
    attributes: dict[str, Any] | None = None,
    *,
    tracer_name: str = "expense-sentinel-agent",
) -> Iterator[RecordedSpan]:
    """Create a linked OpenTelemetry parent-child span with PII-safe attributes.

    Works seamlessly with both full ``opentelemetry-sdk`` (Cloud Trace / OTLP)
    and lightweight local execution while maintaining accurate parent-child
    ``trace_id`` / ``span_id`` propagation across async tasks.
    """
    tracer = setup_distributed_tracing(tracer_name)
    redactor = get_pii_redactor()
    safe_attrs = redactor.redact_payload(attributes or {})

    parent_span_id = _CURRENT_SPAN_ID.get() or None
    trace_id = _CURRENT_TRACE_ID.get() or secrets.token_hex(16)
    span_id = secrets.token_hex(8)

    with tracer.start_as_current_span(name) as otel_span:
        otel_ctx = otel_span.get_span_context()
        if otel_ctx and otel_ctx.is_valid:
            trace_id = f"{otel_ctx.trace_id:032x}"
            span_id = f"{otel_ctx.span_id:016x}"

        for key, value in safe_attrs.items():
            if isinstance(value, (str, bool, int, float)):
                otel_span.set_attribute(key, value)
            else:
                otel_span.set_attribute(key, str(value))

        trace_token = _CURRENT_TRACE_ID.set(trace_id)
        span_token = _CURRENT_SPAN_ID.set(span_id)

        recorded = RecordedSpan(
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            name=name,
            start_time=dt.datetime.now(dt.timezone.utc).isoformat(),
            attributes=safe_attrs,
        )
        t0 = time.perf_counter()
        try:
            yield recorded
        except Exception as exc:
            recorded.status = f"ERROR: {type(exc).__name__}"
            otel_span.set_status(StatusCode.ERROR, str(exc))
            otel_span.record_exception(exc)
            raise
        finally:
            recorded.duration_ms = (time.perf_counter() - t0) * 1000.0
            recorded.end_time = dt.datetime.now(dt.timezone.utc).isoformat()
            _SPAN_BUFFER.append(recorded)
            if len(_SPAN_BUFFER) > _MAX_SPAN_BUFFER:
                del _SPAN_BUFFER[: len(_SPAN_BUFFER) - _MAX_SPAN_BUFFER]
            _CURRENT_TRACE_ID.reset(trace_token)
            _CURRENT_SPAN_ID.reset(span_token)
