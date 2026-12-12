"""Production FastAPI application serving ADK agent, A2A, Pub/Sub triggers, and HITL UI.

Surfaces exposed on a single Cloud Run / Agent Runtime container:
- ADK Web / SSE / Session APIs (`/run`, `/run_sse`, `/apps/app/...`)
- Built-in Agent-to-Agent (A2A) protocol (`/a2a/app`)
- Ambient Pub/Sub push trigger endpoint (`/apps/app/trigger/pubsub`) with
  subscription-name normalization middleware
- Governance & Manager HITL REST API (`/api/...`)
- Vibecoded Enterprise Manager Approval & AgentOps Dashboard (`/dashboard`)
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from a2a.server.tasks import InMemoryTaskStore
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from google.adk.cli.fast_api import get_fast_api_app
from google.adk.runners import Runner
from pydantic import BaseModel, Field

from app.app_utils import services
from app.app_utils.a2a import attach_a2a_routes
from app.config import get_settings
from app.hitl.approval_manager import get_approval_manager
from app.memory.async_consolidator import get_memory_consolidator
from app.memory.persistent_store import get_expense_repository
from app.observability.logging import get_structured_logger
from app.observability.pii_redactor import get_pii_redactor
from app.observability.plugin import get_intent_outcome_tracker
from app.observability.tracing import get_recorded_spans, setup_distributed_tracing
from app.orchestrator import ExpenseSentinelOrchestrator
from app.schemas import export_tool_json_schemas

load_dotenv()

_SETTINGS = get_settings()
_LOGGER = get_structured_logger("expense-sentinel-api")
setup_distributed_tracing(
    service_name=_SETTINGS.service_name,
    enable_cloud_trace=_SETTINGS.enable_otel_cloud_trace,
)

allow_origins = (
    os.getenv("ALLOW_ORIGINS", "").split(",")
    if os.getenv("ALLOW_ORIGINS")
    else None
)
otel_to_cloud = True

AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = Path(AGENT_DIR) / "frontend" / "static"


class FeedbackPayload(BaseModel):
    """Structured user/reviewer feedback payload exported to Cloud Logging."""

    score: float = Field(ge=0.0, le=5.0)
    comment: str = Field(default="", max_length=1000)
    session_id: str = Field(default="")
    claim_id: str = Field(default="")


@contextlib.asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    from app.agent import app as adk_app
    from app.agent import root_agent

    runner = Runner(
        app=adk_app,
        session_service=services.get_session_service(),
        artifact_service=services.get_artifact_service(),
        memory_service=services.get_memory_service(),
        auto_create_session=True,
    )
    fastapi_app.state.runner = runner
    fastapi_app.state.agent_app_name = adk_app.name
    fastapi_app.state.orchestrator = ExpenseSentinelOrchestrator()

    await attach_a2a_routes(
        fastapi_app,
        agent=root_agent,
        runner=runner,
        task_store=InMemoryTaskStore(),
        rpc_path=f"/a2a/{adk_app.name}",
    )
    _LOGGER.info(
        "server_started",
        "Expense Sentinel FastAPI server initialized with ADK, A2A, Pub/Sub, and HITL Dashboard.",
        service=_SETTINGS.service_name,
        environment=_SETTINGS.environment,
    )
    yield
    await get_memory_consolidator().shutdown()


app: FastAPI = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=True,
    artifact_service_uri=services.ARTIFACT_SERVICE_URI,
    allow_origins=allow_origins,
    session_service_uri=services.SESSION_SERVICE_URI,
    otel_to_cloud=otel_to_cloud,
    trigger_sources=["pubsub"],
    lifespan=lifespan,
)
app.title = "Expense Sentinel Agent — Enterprise Governance & HITL API"
app.description = (
    "Multi-agent ADK expense compliance, fraud detection, HITL approval, "
    "and AgentOps observability platform."
)


@app.middleware("http")
async def normalize_pubsub_subscription_middleware(request: Request, call_next):
    """Normalize fully qualified Pub/Sub subscription names into short IDs for session mapping."""
    if request.url.path.endswith("/trigger/pubsub") and request.method == "POST":
        raw_body = await request.body()
        try:
            payload = json.loads(raw_body)
            sub = payload.get("subscription", "")
            if isinstance(sub, str) and "/subscriptions/" in sub:
                payload["subscription"] = sub.rsplit("/subscriptions/", 1)[-1]
                normalized = json.dumps(payload).encode("utf-8")

                async def _receive() -> dict[str, Any]:
                    return {"type": "http.request", "body": normalized, "more_body": False}

                request = Request(request.scope, _receive)
        except (json.JSONDecodeError, ValueError):
            pass
    return await call_next(request)


if STATIC_DIR.exists():
    app.mount(
        "/dashboard/static",
        StaticFiles(directory=str(STATIC_DIR)),
        name="dashboard_static",
    )


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": _SETTINGS.service_name,
        "version": _SETTINGS.agent_version,
        "models": {
            "fast_tier": _SETTINGS.fast_model,
            "pro_tier": _SETTINGS.pro_model,
        },
        "hitl_threshold_usd": _SETTINGS.hitl_approval_threshold_usd,
    }


@app.get("/dashboard")
async def serve_dashboard() -> FileResponse:
    """Serve the Vibecoded Manager Approval & AgentOps Observability UI."""
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Dashboard UI not found")
    return FileResponse(str(index_path))


@app.post("/api/expenses/submit")
async def submit_expense_claim(payload: dict[str, Any]) -> JSONResponse:
    """Run an expense claim through the full governed multi-agent audit pipeline."""
    orchestrator: ExpenseSentinelOrchestrator = getattr(
        app.state, "orchestrator", None
    ) or ExpenseSentinelOrchestrator()
    session_id = payload.pop("session_id", None)
    summary = await orchestrator.process_expense_claim(
        payload, session_id=session_id
    )
    return JSONResponse(content=summary.model_dump(mode="json"))


@app.post("/api/triggers/pubsub-expense")
async def ambient_pubsub_expense_webhook(payload: dict[str, Any]) -> JSONResponse:
    """Ambient Pub/Sub push webhook decoding base64 or plain JSON expense events."""
    message = payload.get("message", payload)
    raw_data = message.get("data", {})
    if isinstance(raw_data, str):
        try:
            claim_data = json.loads(base64.b64decode(raw_data).decode("utf-8"))
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid base64 Pub/Sub message data: {exc}"
            ) from exc
    elif isinstance(raw_data, dict):
        claim_data = raw_data
    else:
        raise HTTPException(status_code=400, detail="Unsupported Pub/Sub payload format")

    orchestrator = getattr(app.state, "orchestrator", None) or ExpenseSentinelOrchestrator()
    summary = await orchestrator.process_expense_claim(claim_data)
    return JSONResponse(content=summary.model_dump(mode="json"))


@app.get("/api/expenses")
async def list_expenses(employee_id: str | None = None, limit: int = 50) -> dict[str, Any]:
    claims = get_expense_repository().list_claims(
        employee_id=employee_id, limit=limit
    )
    return {"claims": claims, "count": len(claims)}


@app.get("/api/approvals/pending")
async def list_pending_approvals() -> dict[str, Any]:
    pending = get_approval_manager().list_pending()
    return {"pending_approvals": pending, "count": len(pending)}


@app.get("/api/approvals")
async def list_all_approvals() -> dict[str, Any]:
    items = get_approval_manager().list_all()
    return {"approvals": items, "count": len(items)}


@app.post("/api/approvals/{approval_id}/decide")
async def decide_approval(approval_id: str, payload: dict[str, Any]) -> JSONResponse:
    decision_payload = {**payload, "approval_id": approval_id}
    result = get_approval_manager().process_human_decision(decision_payload)
    status_code = 200 if result.get("status") == "success" else 400
    return JSONResponse(content=result, status_code=status_code)


@app.get("/api/policies/search")
async def search_policies(q: str) -> dict[str, Any]:
    orchestrator = getattr(app.state, "orchestrator", None) or ExpenseSentinelOrchestrator()
    return orchestrator.answer_policy_question(q)


@app.get("/api/observability/traces")
async def list_traces(trace_id: str | None = None) -> dict[str, Any]:
    spans = get_recorded_spans(trace_id=trace_id)
    return {"spans": spans, "count": len(spans)}


@app.get("/api/observability/audit")
async def list_intent_outcome_audit(limit: int = 100) -> dict[str, Any]:
    live_records = get_intent_outcome_tracker().get_records()
    persisted = get_expense_repository().list_audit_events(limit=limit)
    return {
        "intent_outcome_records": live_records[-limit:],
        "persisted_audit_events": persisted,
    }


@app.post("/api/observability/redact-preview")
async def preview_pii_redaction(payload: dict[str, Any]) -> dict[str, Any]:
    text = str(payload.get("text", ""))
    report = get_pii_redactor().redact_text_with_report(text)
    return {
        "redacted_text": report.redacted_text,
        "redactions_count": report.redactions_count,
        "categories_found": report.categories_found,
        "used_cloud_dlp": report.used_cloud_dlp,
    }


@app.get("/api/schemas")
async def list_tool_schemas() -> dict[str, Any]:
    return {"schemas": export_tool_json_schemas()}


@app.post("/feedback")
async def register_feedback(feedback: FeedbackPayload) -> dict[str, Any]:
    _LOGGER.info(
        "user_feedback_recorded",
        f"Received feedback score={feedback.score}",
        score=feedback.score,
        comment=feedback.comment,
        session_id=feedback.session_id,
        claim_id=feedback.claim_id,
    )
    return {"status": "recorded", "score": feedback.score}


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
