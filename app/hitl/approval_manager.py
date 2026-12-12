"""Human-in-the-Loop (HITL) pause/resume approval workflow manager.

Provides durable, auditable approval gates for high-value (>= $100),
policy-violating, or high-risk expense claims. Works seamlessly with both
ADK ``ToolConfirmation`` / ``ResumabilityConfig`` pauses and the Manager
Approval Dashboard UI.
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import ValidationError

from app.memory.persistent_store import (
    PersistentExpenseRepository,
    get_expense_repository,
)
from app.observability.logging import StructuredAgentLogger, get_structured_logger
from app.observability.tracing import get_current_trace_context, traced_span
from app.schemas import (
    ApprovalDecisionInput,
    ApprovalDecisionOutput,
    ApprovalStatus,
    ToolErrorResponse,
)


class ApprovalWorkflowManager:
    """Manages pending HITL approval requests and manager sign-off decisions."""

    def __init__(
        self,
        repository: PersistentExpenseRepository | None = None,
        logger: StructuredAgentLogger | None = None,
    ) -> None:
        self._repository = repository
        self.logger = logger or get_structured_logger("expense-sentinel-hitl")

    @property
    def repository(self) -> PersistentExpenseRepository:
        return self._repository or get_expense_repository()

    def create_pending_approval(
        self,
        *,
        claim_id: str,
        session_id: str,
        employee_id: str,
        amount_usd: float,
        category: str,
        vendor_name: str,
        risk_level: str,
        risk_summary: str,
        policy_citations: list[str],
    ) -> dict[str, Any]:
        """Persist a paused HITL approval request and emit structured WARNING alert.

        The structured WARNING payload with ``alert_type="expense_review"``
        drives Cloud Monitoring log-based alerts to notify finance managers.
        """
        with traced_span(
            "hitl.create_pending_approval",
            {
                "expense.claim_id": claim_id,
                "expense.amount_usd": amount_usd,
                "expense.risk_level": risk_level,
            },
        ):
            approval_id = f"APR-{uuid.uuid4().hex[:10].upper()}"
            trace_ctx = get_current_trace_context()

            record = self.repository.create_approval_request(
                {
                    "approval_id": approval_id,
                    "claim_id": claim_id,
                    "session_id": session_id,
                    "trace_id": trace_ctx["trace_id"],
                    "employee_id": employee_id,
                    "amount_usd": amount_usd,
                    "category": category,
                    "vendor_name": vendor_name,
                    "risk_level": risk_level,
                    "risk_summary": risk_summary,
                    "policy_citations": policy_citations,
                }
            )

            self.logger.warning(
                "expense_review_alert",
                (
                    f"Human approval required for claim {claim_id} "
                    f"(${amount_usd:.2f}, risk={risk_level})"
                ),
                alert_type="expense_review",
                approval_id=approval_id,
                claim_id=claim_id,
                session_id=session_id,
                employee_id=employee_id,
                amount_usd=amount_usd,
                category=category,
                risk_level=risk_level,
                risk_summary=risk_summary,
                policy_citations=policy_citations,
            )
            return record

    def list_pending(self) -> list[dict[str, Any]]:
        """List all expense claims currently paused awaiting human sign-off."""
        return self.repository.list_approval_requests(
            status=ApprovalStatus.PENDING_HUMAN_APPROVAL.value
        )

    def list_all(self) -> list[dict[str, Any]]:
        """List all approval records (pending and resolved) for audit review."""
        return self.repository.list_approval_requests()

    def process_human_decision(
        self, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate and apply a manager's approve/reject decision, resuming settlement."""
        with traced_span("hitl.process_human_decision", {"approval_id": payload.get("approval_id", "")}):
            try:
                validated = ApprovalDecisionInput.model_validate(payload)
            except ValidationError as exc:
                return ToolErrorResponse(
                    error_code="INVALID_APPROVAL_DECISION",
                    message=f"Approval decision payload failed schema validation: {exc.errors()[0]['msg']}",
                    recovery_instructions=(
                        "Provide valid `approval_id`, `decision` ('approve' or 'reject'), "
                        "`reviewer_id` (min 2 chars), and optional `reviewer_notes`."
                    ),
                    valid_examples=[
                        '{"approval_id": "APR-1234567890", "decision": "approve", "reviewer_id": "mgr-finance-01"}'
                    ],
                ).model_dump(mode="json")

            existing = self.repository.get_approval_request(validated.approval_id)
            if existing is None:
                return ToolErrorResponse(
                    error_code="APPROVAL_ID_NOT_FOUND",
                    message=f"No pending approval found with ID '{validated.approval_id}'.",
                    recovery_instructions=(
                        "Query pending approvals first (`GET /api/approvals/pending`) to obtain "
                        "a valid active `approval_id`, then resubmit the manager decision."
                    ),
                    valid_examples=["APR-A1B2C3D4E5"],
                ).model_dump(mode="json")

            if existing["status"] != ApprovalStatus.PENDING_HUMAN_APPROVAL.value:
                return ToolErrorResponse(
                    error_code="APPROVAL_ALREADY_DECIDED",
                    message=(
                        f"Approval '{validated.approval_id}' was already finalized "
                        f"with status '{existing['status']}'."
                    ),
                    recovery_instructions=(
                        "Do not resubmit decisions for finalized approvals. Inspect the "
                        "audit ledger to review the existing decision."
                    ),
                    retryable=False,
                ).model_dump(mode="json")

            final_status = (
                ApprovalStatus.APPROVED_BY_HUMAN
                if validated.decision == "approve"
                else ApprovalStatus.REJECTED_BY_HUMAN
            )

            updated = self.repository.resolve_approval_request(
                approval_id=validated.approval_id,
                final_status=final_status.value,
                reviewer_id=validated.reviewer_id,
                reviewer_notes=validated.reviewer_notes,
            )
            assert updated is not None

            self.logger.info(
                "human_approval_decision_recorded",
                (
                    f"Manager {validated.reviewer_id} {validated.decision}d "
                    f"claim {updated['claim_id']} (approval {validated.approval_id})"
                ),
                approval_id=validated.approval_id,
                claim_id=updated["claim_id"],
                final_status=final_status.value,
                reviewer_id=validated.reviewer_id,
                reviewer_notes=validated.reviewer_notes,
            )

            return ApprovalDecisionOutput(
                approval_id=validated.approval_id,
                claim_id=updated["claim_id"],
                final_status=final_status,
                reviewer_id=validated.reviewer_id,
                decided_at=updated["decided_at"],
                message=(
                    f"Claim {updated['claim_id']} (${updated['amount_usd']:.2f}) "
                    f"has been {final_status.value} by {validated.reviewer_id}."
                ),
            ).model_dump(mode="json")


_DEFAULT_MANAGER: ApprovalWorkflowManager | None = None


def get_approval_manager() -> ApprovalWorkflowManager:
    """Return process-wide singleton ``ApprovalWorkflowManager``."""
    global _DEFAULT_MANAGER
    if _DEFAULT_MANAGER is None:
        _DEFAULT_MANAGER = ApprovalWorkflowManager()
    return _DEFAULT_MANAGER


def set_approval_manager(manager: ApprovalWorkflowManager | None) -> None:
    """Override the singleton approval manager (used in tests)."""
    global _DEFAULT_MANAGER
    _DEFAULT_MANAGER = manager
