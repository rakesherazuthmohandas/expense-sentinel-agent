"""Unit tests for Category 1: Tool & Interface Design (docstrings, naming, JSON schemas, guided errors)."""

from __future__ import annotations

import inspect
import tempfile
import unittest
from pathlib import Path

from app.memory.persistent_store import (
    PersistentExpenseRepository,
    set_expense_repository,
)
from app.schemas import export_tool_json_schemas
from app.tools import (
    auto_approve_compliant_expense,
    calculate_per_diem_allowance,
    confirm_audit_quality_passed,
    detect_duplicate_expense_claims,
    escalate_high_value_expense_for_human_approval,
    lookup_vendor_risk_profile,
    record_human_approval_decision,
    requires_human_confirmation_predicate,
    retrieve_employee_expense_history,
    search_policy_knowledge_base,
    validate_expense_against_policy,
)

ALL_TOOLS = (
    validate_expense_against_policy,
    calculate_per_diem_allowance,
    detect_duplicate_expense_claims,
    lookup_vendor_risk_profile,
    auto_approve_compliant_expense,
    escalate_high_value_expense_for_human_approval,
    record_human_approval_decision,
    confirm_audit_quality_passed,
    search_policy_knowledge_base,
    retrieve_employee_expense_history,
)


class TestToolAndInterfaceDesign(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.repo = PersistentExpenseRepository(
            db_path=str(Path(self._tmpdir.name) / "tools_test.db"),
            seed_demo_data=True,
        )
        set_expense_repository(self.repo)

    def tearDown(self) -> None:
        set_expense_repository(None)
        self.repo.close()
        self._tmpdir.cleanup()

    def test_all_tools_have_comprehensive_docstrings_and_descriptive_names(self) -> None:
        generic_names = {"update_db", "process", "run", "do_task", "helper"}
        for fn in ALL_TOOLS:
            self.assertNotIn(fn.__name__, generic_names)
            self.assertGreaterEqual(
                len(fn.__name__.split("_")),
                3,
                f"Tool name '{fn.__name__}' should be descriptive and action-oriented.",
            )
            doc = inspect.getdoc(fn) or ""
            self.assertIn("Args:", doc, f"{fn.__name__} missing Args docstring section")
            self.assertIn("Returns:", doc, f"{fn.__name__} missing Returns docstring section")
            self.assertGreater(len(doc), 120)

    def test_explicit_json_schemas_exported_with_constraints(self) -> None:
        schemas = export_tool_json_schemas()
        self.assertIn("ExpenseClaimInput", schemas)
        self.assertIn("RiskAuditReport", schemas)
        self.assertIn("ToolErrorResponse", schemas)
        claim_props = schemas["ExpenseClaimInput"]["properties"]
        self.assertEqual(claim_props["amount_usd"]["exclusiveMinimum"], 0.0)
        self.assertEqual(claim_props["amount_usd"]["maximum"], 50000.0)
        self.assertIn("pattern", claim_props["claim_id"])

    def test_guided_error_handling_for_invalid_category_and_per_diem(self) -> None:
        err = validate_expense_against_policy(
            claim_id="EXP-2026-9999",
            employee_id="emp-alex-01",
            amount_usd=50.0,
            category="invalid_party_category",
            vendor_name="Harbor Bistro Cafe",
            expense_date="2026-11-20",
            description="Synthetic invalid category test.",
        )
        self.assertEqual(err["status"], "error")
        self.assertEqual(err["error_code"], "SCHEMA_VALIDATION_FAILED")
        self.assertIn("recovery_instructions", err)
        self.assertIn("meals", err["recovery_instructions"])
        self.assertTrue(err["retryable"])

        per_diem_err = calculate_per_diem_allowance(
            city="Austin", category="software", days=2, claimed_amount_usd=50.0
        )
        self.assertEqual(per_diem_err["status"], "error")
        self.assertEqual(per_diem_err["error_code"], "NON_PER_DIEM_CATEGORY")
        self.assertIn("meals", per_diem_err["recovery_instructions"])

    def test_auto_approve_refuses_high_value_claim_with_guided_recovery(self) -> None:
        err = auto_approve_compliant_expense(
            claim_id="EXP-2026-8888",
            employee_id="emp-maya-02",
            amount_usd=250.0,
            category="lodging",
            vendor_name="CloudNine Suites",
            expense_date="2026-11-20",
            description="Two-night stay.",
        )
        self.assertEqual(err["status"], "error")
        self.assertEqual(err["error_code"], "HITL_THRESHOLD_EXCEEDED")
        self.assertIn(
            "escalate_high_value_expense_for_human_approval",
            err["recovery_instructions"],
        )

    def test_conditional_hitl_predicate_boundary(self) -> None:
        self.assertFalse(
            requires_human_confirmation_predicate(amount_usd=49.99, risk_level="low")
        )
        self.assertTrue(
            requires_human_confirmation_predicate(amount_usd=100.0, risk_level="low")
        )
        self.assertTrue(
            requires_human_confirmation_predicate(amount_usd=25.0, risk_level="high")
        )

    def test_duplicate_detection_and_vendor_risk_lookup(self) -> None:
        dup = detect_duplicate_expense_claims(
            claim_id="EXP-2026-9001",
            employee_id="emp-alex-01",
            vendor_name="Harbor Bistro Cafe",
            amount_usd=48.50,
            expense_date="2026-11-11",
        )
        self.assertTrue(dup["is_potential_duplicate"])
        self.assertIn("EXP-2026-0001", dup["matching_claim_ids"])

        watchlist = lookup_vendor_risk_profile("ShadowShell Consulting LLC")
        self.assertEqual(watchlist["trust_tier"], "watchlist")
        self.assertGreater(watchlist["risk_score"], 0.9)


if __name__ == "__main__":
    unittest.main()
