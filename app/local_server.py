"""Lightweight zero-extra-dependency HTTP server for local dashboard & API testing.

Exposes the exact same `/dashboard`, `/healthz`, and `/api/...` routes as
``app/fast_api_app.py`` using Python's standard ``http.server`` + ``asyncio``,
enabling instant local verification and interactive demos even when container
dependencies (FastAPI/Uvicorn) are not installed on the host.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.config import get_settings
from app.hitl.approval_manager import get_approval_manager
from app.memory.persistent_store import get_expense_repository
from app.observability.logging import get_structured_logger
from app.observability.pii_redactor import get_pii_redactor
from app.observability.plugin import get_intent_outcome_tracker
from app.observability.tracing import get_recorded_spans
from app.orchestrator import ExpenseSentinelOrchestrator
from app.schemas import export_tool_json_schemas

_LOGGER = get_structured_logger("expense-sentinel-local-server")
_ROOT_DIR = Path(__file__).resolve().parent.parent
_STATIC_DIR = _ROOT_DIR / "frontend" / "static"


def create_local_server(
    host: str = "127.0.0.1",
    port: int = 8081,
    orchestrator: ExpenseSentinelOrchestrator | None = None,
) -> ThreadingHTTPServer:
    """Create a configured local ``ThreadingHTTPServer`` serving the dashboard & API."""
    orch = orchestrator or ExpenseSentinelOrchestrator()
    settings = get_settings()

    class ExpenseSentinelHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            _LOGGER.info(
                "http_access",
                f"HTTP {format % args}",
                client=self.client_address[0],
            )

        def _send_json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path) -> None:
            if not path.exists() or not path.is_file():
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(str(path))
            content = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                return json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in {"/", "/dashboard"}:
                self._send_file(_STATIC_DIR / "index.html")
                return
            if path.startswith("/dashboard/static/"):
                rel = path.removeprefix("/dashboard/static/")
                candidate = (_STATIC_DIR / rel).resolve()
                if str(candidate).startswith(str(_STATIC_DIR.resolve())):
                    self._send_file(candidate)
                    return
                self._send_json({"error": "Forbidden"}, status=HTTPStatus.FORBIDDEN)
                return
            if path == "/healthz":
                self._send_json(
                    {
                        "status": "ok",
                        "service": settings.service_name,
                        "version": settings.agent_version,
                        "models": {
                            "fast_tier": settings.fast_model,
                            "pro_tier": settings.pro_model,
                        },
                        "hitl_threshold_usd": settings.hitl_approval_threshold_usd,
                    }
                )
                return
            if path == "/api/expenses":
                emp = qs.get("employee_id", [None])[0]
                claims = get_expense_repository().list_claims(employee_id=emp)
                self._send_json({"claims": claims, "count": len(claims)})
                return
            if path == "/api/approvals/pending":
                items = get_approval_manager().list_pending()
                self._send_json({"pending_approvals": items, "count": len(items)})
                return
            if path == "/api/approvals":
                items = get_approval_manager().list_all()
                self._send_json({"approvals": items, "count": len(items)})
                return
            if path == "/api/policies/search":
                query = qs.get("q", [""])[0]
                self._send_json(orch.answer_policy_question(query))
                return
            if path == "/api/observability/traces":
                tid = qs.get("trace_id", [None])[0]
                spans = get_recorded_spans(trace_id=tid)
                self._send_json({"spans": spans, "count": len(spans)})
                return
            if path == "/api/observability/audit":
                live = get_intent_outcome_tracker().get_records()
                persisted = get_expense_repository().list_audit_events(limit=100)
                self._send_json(
                    {
                        "intent_outcome_records": live[-100:],
                        "persisted_audit_events": persisted,
                    }
                )
                return
            if path == "/api/schemas":
                self._send_json({"schemas": export_tool_json_schemas()})
                return

            self._send_json({"error": f"Unknown route: {path}"}, status=404)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._read_json_body()

            if path == "/api/expenses/submit":
                session_id = body.pop("session_id", None)
                summary = asyncio.run(
                    orch.process_expense_claim(body, session_id=session_id)
                )
                self._send_json(summary.model_dump(mode="json"))
                return

            if path.startswith("/api/approvals/") and path.endswith("/decide"):
                approval_id = path.removeprefix("/api/approvals/").removesuffix(
                    "/decide"
                )
                result = get_approval_manager().process_human_decision(
                    {**body, "approval_id": approval_id}
                )
                code = 200 if result.get("status") == "success" else 400
                self._send_json(result, status=code)
                return

            if path == "/api/observability/redact-preview":
                report = get_pii_redactor().redact_text_with_report(
                    str(body.get("text", ""))
                )
                self._send_json(
                    {
                        "redacted_text": report.redacted_text,
                        "redactions_count": report.redactions_count,
                        "categories_found": report.categories_found,
                        "used_cloud_dlp": report.used_cloud_dlp,
                    }
                )
                return

            self._send_json({"error": f"Unknown POST route: {path}"}, status=404)

    return ThreadingHTTPServer((host, port), ExpenseSentinelHandler)


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8081"))
    server = create_local_server(host=host, port=port)
    _LOGGER.info(
        "local_dashboard_started",
        f"Expense Sentinel local dashboard listening at http://{host}:{port}/dashboard",
        host=host,
        port=port,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()
