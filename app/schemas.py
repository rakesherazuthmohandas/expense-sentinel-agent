"""Strict Pydantic v2 JSON schemas for all tools, agents, and API payloads.

Provides explicit input and output validation contracts to constrain LLM tool
arguments, validate structured agent outputs, and return deterministic guided
error recovery payloads.
"""

from __future__ import annotations

import datetime as dt
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ExpenseCategory(StrEnum):
    """Supported enterprise expense categories."""

    TRAVEL = "travel"
    MEALS = "meals"
    LODGING = "lodging"
    SOFTWARE = "software"
    EQUIPMENT = "equipment"
    CLIENT_ENTERTAINMENT = "client_entertainment"
    TRAINING = "training"


class RiskLevel(StrEnum):
    """Risk classification emitted by the compliance and fraud pipeline."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ApprovalStatus(StrEnum):
    """Lifecycle states of an enterprise expense claim."""

    AUTO_APPROVED = "auto_approved"
    PENDING_HUMAN_APPROVAL = "pending_human_approval"
    APPROVED_BY_HUMAN = "approved_by_human"
    REJECTED_BY_HUMAN = "rejected_by_human"
    BLOCKED_BY_GUARDRAIL = "blocked_by_guardrail"


class ToolErrorResponse(BaseModel):
    """Structured guided error payload returned to the LLM for self-recovery."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["error"] = "error"
    error_code: str = Field(
        description="Machine-readable error identifier (e.g., INVALID_CATEGORY)."
    )
    message: str = Field(
        description="Human-readable summary of why the tool invocation failed."
    )
    recovery_instructions: str = Field(
        description="Explicit step-by-step instructions telling the LLM how to correct and retry."
    )
    valid_examples: list[str] = Field(
        default_factory=list,
        description="Concrete valid example values or parameter formats.",
    )
    retryable: bool = Field(
        default=True,
        description="Whether the LLM should correct arguments and retry the tool call.",
    )


class ExpenseClaimInput(BaseModel):
    """Strict validated input schema for an employee expense reimbursement claim."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    claim_id: str = Field(
        min_length=4,
        max_length=64,
        pattern=r"^[A-Z0-9][A-Z0-9_-]{3,63}$",
        description="Unique uppercase expense claim identifier (e.g., EXP-2026-0042).",
    )
    employee_id: str = Field(
        min_length=3,
        max_length=40,
        pattern=r"^[A-Za-z0-9._@-]{3,40}$",
        description="Synthetic employee ID or corporate handle submitting the claim.",
    )
    department: str = Field(
        default="engineering",
        min_length=2,
        max_length=60,
        description="Cost center / department name (e.g., engineering, sales, operations).",
    )
    amount_usd: float = Field(
        gt=0.0,
        le=50000.0,
        description="Claimed expense amount in USD (must be > 0 and <= 50,000).",
    )
    currency: Literal["USD", "EUR", "GBP", "CAD", "JPY"] = Field(
        default="USD",
        description="ISO-4217 currency code of the original receipt.",
    )
    category: ExpenseCategory = Field(
        description="Expense category matching the enterprise chart of accounts.",
    )
    vendor_name: str = Field(
        min_length=2,
        max_length=120,
        description="Merchant or vendor name listed on the invoice/receipt.",
    )
    expense_date: str = Field(
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="Date the expense was incurred in ISO format (YYYY-MM-DD).",
    )
    description: str = Field(
        min_length=5,
        max_length=1000,
        description="Business justification explaining why the expense was incurred.",
    )
    city: str = Field(
        default="Austin",
        min_length=2,
        max_length=80,
        description="City where the expense occurred (used for per-diem calculation).",
    )
    receipt_attached: bool = Field(
        default=True,
        description="Whether an itemized receipt artifact is attached.",
    )

    @field_validator("expense_date")
    @classmethod
    def validate_iso_date(cls, value: str) -> str:
        """Ensure expense_date is a real calendar date."""
        try:
            dt.date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(
                f"'{value}' is not a valid calendar date. Use YYYY-MM-DD (e.g., 2026-11-15)."
            ) from exc
        return value


class PolicyValidationResult(BaseModel):
    """Structured output of ``validate_expense_against_policy``."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["success"] = "success"
    claim_id: str
    is_compliant: bool = Field(
        description="True when zero hard policy violations were detected."
    )
    requires_human_approval: bool = Field(
        description="True when amount >= threshold, missing receipt, or policy exception."
    )
    category_limit_usd: float = Field(
        description="Maximum allowed spend per claim for this category."
    )
    violations: list[str] = Field(
        default_factory=list,
        description="Hard enterprise policy breaches that require escalation or rejection.",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Soft advisory warnings for the reviewer.",
    )
    policy_citations: list[str] = Field(
        default_factory=list,
        description="Enterprise policy clause IDs applied during validation.",
    )


class DuplicateCheckResult(BaseModel):
    """Structured output of ``detect_duplicate_expense_claims``."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["success"] = "success"
    claim_id: str
    is_potential_duplicate: bool
    matching_claim_ids: list[str] = Field(default_factory=list)
    similarity_score: float = Field(ge=0.0, le=1.0)
    explanation: str


class VendorRiskAssessment(BaseModel):
    """Structured output of ``lookup_vendor_risk_profile``."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["success"] = "success"
    vendor_name: str
    normalized_vendor: str
    trust_tier: Literal["preferred", "standard", "unverified", "watchlist"]
    risk_score: float = Field(ge=0.0, le=1.0)
    risk_flags: list[str] = Field(default_factory=list)
    notes: str


class PerDiemCalculationResult(BaseModel):
    """Structured output of ``calculate_per_diem_allowance``."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["success"] = "success"
    city: str
    category: ExpenseCategory
    days: int = Field(ge=1, le=30)
    daily_cap_usd: float
    total_allowance_usd: float
    claimed_amount_usd: float
    within_allowance: bool
    overage_usd: float = Field(ge=0.0)


class RiskAuditReport(BaseModel):
    """Structured output schema produced by the Pro Risk Synthesis Agent."""

    model_config = ConfigDict(extra="forbid")

    claim_id: str = Field(description="Expense claim identifier being audited.")
    risk_level: RiskLevel = Field(description="Synthesized risk severity level.")
    risk_score: float = Field(
        ge=0.0,
        le=1.0,
        description="Normalized risk score from 0.0 (no risk) to 1.0 (critical fraud/policy risk).",
    )
    recommended_action: Literal[
        "auto_approve", "escalate_to_human", "reject_policy_violation"
    ] = Field(description="Next workflow settlement action.")
    policy_violations: list[str] = Field(
        default_factory=list,
        description="Consolidated list of policy violations cited from tool outputs.",
    )
    fraud_signals: list[str] = Field(
        default_factory=list,
        description="Consolidated list of duplicate or vendor anomalies.",
    )
    policy_citations: list[str] = Field(
        default_factory=list,
        description="Policy reference IDs supporting the audit verdict.",
    )
    executive_summary: str = Field(
        min_length=10,
        description="Concise, grounded audit explanation for finance leadership.",
    )


class ApprovalDecisionInput(BaseModel):
    """Strict input schema for recording a human manager's HITL decision."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    approval_id: str = Field(min_length=4, max_length=80)
    decision: Literal["approve", "reject"]
    reviewer_id: str = Field(
        min_length=2,
        max_length=80,
        description="Synthetic reviewer identifier (e.g., mgr-finance-01).",
    )
    reviewer_notes: str = Field(
        default="",
        max_length=500,
        description="Manager rationale recorded into the immutable audit log.",
    )


class ApprovalDecisionOutput(BaseModel):
    """Structured output confirming a recorded HITL decision."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["success"] = "success"
    approval_id: str
    claim_id: str
    final_status: ApprovalStatus
    reviewer_id: str
    decided_at: str
    message: str


class ExpenseWorkflowSummary(BaseModel):
    """Top-level API response summarizing a completed or paused expense audit."""

    claim_id: str
    trace_id: str
    session_id: str
    status: ApprovalStatus
    model_routing_decisions: list[dict[str, Any]] = Field(default_factory=list)
    policy_validation: dict[str, Any] = Field(default_factory=dict)
    duplicate_check: dict[str, Any] = Field(default_factory=dict)
    vendor_risk: dict[str, Any] = Field(default_factory=dict)
    risk_audit: dict[str, Any] = Field(default_factory=dict)
    self_eval_verdict: dict[str, Any] = Field(default_factory=dict)
    approval_request: dict[str, Any] | None = None
    guardrail_report: dict[str, Any] = Field(default_factory=dict)
    compaction_stats: dict[str, Any] = Field(default_factory=dict)
    memory_consolidation_scheduled: bool = False


def export_tool_json_schemas() -> dict[str, dict[str, Any]]:
    """Export canonical JSON Schema documents for all core tool I/O models."""
    models = (
        ExpenseClaimInput,
        PolicyValidationResult,
        DuplicateCheckResult,
        VendorRiskAssessment,
        PerDiemCalculationResult,
        RiskAuditReport,
        ApprovalDecisionInput,
        ApprovalDecisionOutput,
        ToolErrorResponse,
    )
    return {model.__name__: model.model_json_schema() for model in models}
