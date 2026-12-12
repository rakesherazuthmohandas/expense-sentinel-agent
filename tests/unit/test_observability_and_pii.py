"""Unit tests for Category 4 (Observability & Tracing) and Secret Manager integration."""

from __future__ import annotations

import io
import json
import types as pytypes
import unittest

from app.observability.logging import get_structured_logger
from app.observability.pii_redactor import PIIRedactor
from app.observability.plugin import IntentOutcomeTracker
from app.observability.tracing import (
    clear_recorded_spans,
    get_recorded_spans,
    traced_span,
)
from app.security.secrets import SecretManagerConfigProvider


class TestObservabilityPiiAndSecrets(unittest.TestCase):
    def setUp(self) -> None:
        clear_recorded_spans()

    def test_pii_redactor_scrubs_all_sensitive_entities(self) -> None:
        redactor = PIIRedactor(enable_cloud_dlp=False)
        sample = (
            "Email: alex.demo@example.com | Phone: 512-555-0199 | "
            "SSN: 123-45-6789 | Card: 4532-0151-1283-0366 | "
            "IP: 192.168.1.45 | Key: AIzaSySyntheticTestKey1234567890"
        )
        report = redactor.redact_text_with_report(sample)
        self.assertGreaterEqual(report.redactions_count, 6)
        for raw in (
            "alex.demo@example.com",
            "512-555-0199",
            "123-45-6789",
            "4532-0151-1283-0366",
            "192.168.1.45",
            "AIzaSySyntheticTestKey1234567890",
        ):
            self.assertNotIn(raw, report.redacted_text)

    def test_pii_redactor_calls_cloud_dlp_client_when_enabled(self) -> None:
        called = {"count": 0}

        class FakeDlpClient:
            def deidentify_content(self, *, request):
                called["count"] += 1
                val = request["item"]["value"].replace(
                    "alex@example.com", "[EMAIL_ADDRESS]"
                )
                return pytypes.SimpleNamespace(item=pytypes.SimpleNamespace(value=val))

        redactor = PIIRedactor(
            enable_cloud_dlp=True,
            project_id="synthetic-test-project",
            dlp_client=FakeDlpClient(),
        )
        report = redactor.redact_text_with_report("Contact alex@example.com")
        self.assertEqual(called["count"], 1)
        self.assertTrue(report.used_cloud_dlp)
        self.assertNotIn("alex@example.com", report.redacted_text)

    def test_structured_json_logging_and_intent_outcome_correlation(self) -> None:
        buf = io.StringIO()
        logger = get_structured_logger("test-json-logger", stream=buf)
        tracker = IntentOutcomeTracker(logger=logger)

        with traced_span("test.root_request", {"claim_id": "EXP-2026-5555"}) as root:
            with traced_span("test.child_tool", {"tool": "validate"}) as child:
                action_id = tracker.record_intent(
                    session_id="sess-log-1",
                    actor="policy_compliance_auditor",
                    action_type="tool_call",
                    action_name="validate_expense_against_policy",
                    intended_goal="Validate claim for alex@example.com",
                    inputs={"api_key": "should-never-appear", "amount": 50.0},
                )
                tracker.record_outcome(
                    action_id,
                    status="success",
                    outcome={"is_compliant": True},
                    matched_intent=True,
                )

        # Verify OpenTelemetry parent-child span linkage
        spans = get_recorded_spans(trace_id=root.trace_id)
        self.assertEqual(len(spans), 2)
        child_span = next(s for s in spans if s["name"] == "test.child_tool")
        self.assertEqual(child_span["parent_span_id"], root.span_id)
        self.assertEqual(child_span["trace_id"], child.trace_id)

        # Verify structured JSON log output with intent/outcome & PII scrubbing
        lines = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["metadata"]["phase"], "intent")
        self.assertEqual(lines[1]["metadata"]["phase"], "outcome")
        self.assertEqual(
            lines[0]["metadata"]["action_id"], lines[1]["metadata"]["action_id"]
        )
        self.assertEqual(lines[0]["trace_id"], root.trace_id)
        self.assertNotIn("alex@example.com", buf.getvalue())
        self.assertNotIn("should-never-appear", buf.getvalue())

    def test_secret_manager_provider_fetches_secret_via_gsm_client(self) -> None:
        class FakeSecretClient:
            def access_secret_version(self, *, request):
                assert (
                    request["name"]
                    == "projects/synthetic-proj/secrets/my-api-secret/versions/latest"
                )
                return pytypes.SimpleNamespace(
                    payload=pytypes.SimpleNamespace(data=b"resolved-from-gsm-value")
                )

        provider = SecretManagerConfigProvider(
            project_id="synthetic-proj",
            environment="prod",
            client=FakeSecretClient(),
        )
        value = provider.get_secret("my-api-secret", required=True)
        self.assertEqual(value, "resolved-from-gsm-value")


if __name__ == "__main__":
    unittest.main()
