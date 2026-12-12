"""End-to-end HTTP integration test driving the Dashboard UI and REST APIs."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from app.hitl.approval_manager import ApprovalWorkflowManager, set_approval_manager
from app.local_server import create_local_server
from app.memory.persistent_store import (
    PersistentExpenseRepository,
    set_expense_repository,
)
from app.orchestrator import ExpenseSentinelOrchestrator


class TestServerEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.repo = PersistentExpenseRepository(
            db_path=str(Path(self._tmpdir.name) / "server_e2e.db"),
            seed_demo_data=True,
        )
        self.approval_mgr = ApprovalWorkflowManager(repository=self.repo)
        set_expense_repository(self.repo)
        set_approval_manager(self.approval_mgr)

        orch = ExpenseSentinelOrchestrator(
            repository=self.repo,
            approval_manager=self.approval_mgr,
        )
        self.server = create_local_server(host="127.0.0.1", port=0, orchestrator=orch)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        set_expense_repository(None)
        set_approval_manager(None)
        self.repo.close()
        self._tmpdir.cleanup()

    def _request_json(
        self, path: str, *, method: str = "GET", body: dict | None = None
    ) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        with self.opener.open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_health_dashboard_and_full_hitl_http_flow(self) -> None:
        # 1. Health check
        status, health = self._request_json("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

        # 2. Dashboard HTML loads
        with self.opener.open(f"{self.base_url}/dashboard", timeout=10) as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("Expense Sentinel Agent", html)

        # 3. Submit high-value expense -> pauses for HITL
        status, submitted = self._request_json(
            "/api/expenses/submit",
            method="POST",
            body={
                "claim_id": "EXP-2026-4001",
                "employee_id": "emp-maya-02",
                "amount_usd": 310.0,
                "category": "lodging",
                "vendor_name": "CloudNine Suites",
                "expense_date": "2026-11-26",
                "city": "Chicago",
                "description": "Conference hotel stay with email maya@example.com.",
                "receipt_attached": True,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(submitted["status"], "pending_human_approval")
        approval_id = submitted["approval_request"]["approval_id"]

        # 4. Pending queue lists the paused approval
        status, queue = self._request_json("/api/approvals/pending")
        self.assertEqual(status, 200)
        self.assertEqual(queue["count"], 1)

        # 5. Manager approves via HTTP endpoint
        status, decision = self._request_json(
            f"/api/approvals/{approval_id}/decide",
            method="POST",
            body={
                "decision": "approve",
                "reviewer_id": "mgr-finance-01",
                "reviewer_notes": "Verified conference registration.",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(decision["final_status"], "approved_by_human")

        # 6. Observability traces, intent/outcome audit, policy search, schemas
        _, traces = self._request_json("/api/observability/traces")
        self.assertGreater(traces["count"], 0)

        _, audit = self._request_json("/api/observability/audit")
        self.assertGreater(len(audit["persisted_audit_events"]), 0)

        _, policy = self._request_json("/api/policies/search?q=meals+per+diem")
        self.assertGreater(policy["match_count"], 0)

        _, redacted = self._request_json(
            "/api/observability/redact-preview",
            method="POST",
            body={"text": "SSN 123-45-6789 email demo@example.com"},
        )
        self.assertEqual(redacted["redactions_count"], 2)
        self.assertNotIn("123-45-6789", redacted["redacted_text"])

        _, schemas = self._request_json("/api/schemas")
        self.assertIn("ExpenseClaimInput", schemas["schemas"])


if __name__ == "__main__":
    unittest.main()
