"""Descriptively named, Pydantic-validated enterprise expense tools with guided error recovery.

Every tool follows AgentOps Tool & Interface Design standards:
1. Comprehensive Google-style docstrings explaining purpose, arguments, and outputs.
2. Specific action-oriented names (e.g., ``validate_expense_against_policy``,
   ``escalate_high_value_expense_for_human_approval``).
3. Strict Pydantic v2 input and output JSON schema validation.
4. Guided error handling returning ``ToolErrorResponse`` with concrete recovery
   instructions instead of raising unhandled exceptions.
5. Explicit Human-in-the-Loop confirmation checks for high-stakes actions.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from app.config import get_settings
from app.hitl.approval_manager import get_approval_manager
from app.memory.persistent_store import get_expense_repository
from app.observability.logging import get_structured_logger
from app.observability.tracing import get_current_trace_context, traced_span
from app.schemas import (
    ApprovalStatus,
    DuplicateCheckResult,
    ExpenseCategory,
    ExpenseClaimInput,
    PerDiemCalculationResult,
    PolicyValidationResult,
    ToolErrorResponse,
    VendorRiskAssessment,
)

_LOGGER = get_structured_logger("expense-sentinel-tools")

# Category spending limits (USD) governed by corporate finance policies
_CATEGORY_LIMITS_USD: dict[ExpenseCategory, float] = {
    ExpenseCategory.MEALS: 110.0,
    ExpenseCategory.LODGING: 1500.0,
    ExpenseCategory.TRAVEL: 2500.0,
    ExpenseCategory.SOFTWARE: 500.0,
    ExpenseCategory.EQUIPMENT: 1500.0,
    ExpenseCategory.CLIENT_ENTERTAINMENT: 500.0,
    ExpenseCategory.TRAINING: 2000.0,
}

_TIER1_CITIES = {
    "new york",
    "san francisco",
    "london",
    "tokyo",
    "zurich",
    "singapore",
}

_DAILY_PER_DIEM_CAPS: dict[str, dict[ExpenseCategory, float]] = {
    "tier1": {
        ExpenseCategory.MEALS: 110.0,
        ExpenseCategory.LODGING: 375.0,
        ExpenseCategory.TRAVEL: 600.0,
    },
    "standard": {
        ExpenseCategory.MEALS: 75.0,
        ExpenseCategory.LODGING: 275.0,
        ExpenseCategory.TRAVEL: 450.0,
    },
}

_VENDOR_DIRECTORY: dict[str, dict[str, Any]] = {
    "harbor bistro cafe": {
        "trust_tier": "preferred",
        "risk_score": 0.05,
        "risk_flags": [],
        "notes": "Verified local catering & meal vendor with clean audit history.",
    },
    "cloudnine suites": {
        "trust_tier": "preferred",
        "risk_score": 0.08,
        "risk_flags": [],
        "notes": "Preferred corporate lodging partner with negotiated nightly caps.",
    },
    "devflow analytics": {
        "trust_tier": "preferred",
        "risk_score": 0.06,
        "risk_flags": [],
        "notes": "Pre-approved SaaS developer tooling supplier.",
    },
    "metrorail transit": {
        "trust_tier": "preferred",
        "risk_score": 0.04,
        "risk_flags": [],
        "notes": "Public ground transit authority; low fraud profile.",
    },
    "skypath airlines": {
        "trust_tier": "standard",
        "risk_score": 0.12,
        "risk_flags": [],
        "notes": "Standard commercial carrier; verify cabin class on flights > $800.",
    },
    "shadowshell consulting llc": {
        "trust_tier": "watchlist",
        "risk_score": 0.94,
        "risk_flags": [
            "WATCHLIST_SHELL_ENTITY",
            "PRIOR_DISPUTED_INVOICES",
        ],
        "notes": "Flagged on synthetic finance watchlist for irregular shell invoicing.",
    },
    "cryptofast giftcards": {
        "trust_tier": "watchlist",
        "risk_score": 0.97,
        "risk_flags": [
            "PROHIBITED_GIFT_CARD_OR_CRYPTO_MERCHANT",
            "HIGH_FRAUD_RISK",
        ],
        "notes": "Cash-equivalent gift card/crypto merchant prohibited under POL-FIN-007.",
    },
}

_PROHIBITED_KEYWORDS = (
    "gift card",
    "crypto",
    "casino",
    "personal vacation",
    "alcohol only",
)


def _format_validation_error(
    exc: ValidationError,
    *,
    tool_name: str,
) -> dict[str, Any]:
    """Convert Pydantic validation errors into structured guided recovery advice."""
    first = exc.errors()[0]
    field_path = ".".join(str(p) for p in first.get("loc", ("payload",)))
    detail = first.get("msg", "Invalid argument value.")
    supported_categories = [c.value for c in ExpenseCategory]

    return ToolErrorResponse(
        error_code="SCHEMA_VALIDATION_FAILED",
        message=f"Tool '{tool_name}' rejected invalid field '{field_path}': {detail}",
        recovery_instructions=(
            f"Correct parameter '{field_path}' and call '{tool_name}' again. "
            f"Ensure `claim_id` matches uppercase pattern 'EXP-YYYY-NNNN', "
            f"`amount_usd` is a positive number <= 50000, `expense_date` is YYYY-MM-DD, "
            f"and `category` is one of {supported_categories}."
        ),
        valid_examples=[
            "claim_id='EXP-2026-0101'",
            f"category='{ExpenseCategory.MEALS.value}'",
            "expense_date='2026-11-20'",
            "amount_usd=64.50",
        ],
        retryable=True,
    ).model_dump(mode="json")


def validate_expense_against_policy(
    claim_id: str,
    employee_id: str,
    amount_usd: float,
    category: str,
    vendor_name: str,
    expense_date: str,
    description: str,
    city: str = "Austin",
    department: str = "engineering",
    currency: str = "USD",
    receipt_attached: bool = True,
) -> dict[str, Any]:
    """Validate an employee expense claim against corporate finance policies.

    Checks Pydantic input schemas, corporate category spending caps, itemized
    receipt requirements (> $25 under POL-FIN-002), prohibited spend keywords,
    and the mandatory $100 human-in-the-loop approval threshold (POL-FIN-001).

    Args:
        claim_id: Unique uppercase claim identifier (e.g., ``"EXP-2026-0042"``).
        employee_id: Synthetic employee handle submitting the claim.
        amount_usd: Total expense amount converted to USD (must be > 0 and <= 50,000).
        category: Expense category (one of ``travel``, ``meals``, ``lodging``,
            ``software``, ``equipment``, ``client_entertainment``, ``training``).
        vendor_name: Merchant or supplier name printed on the receipt.
        expense_date: Calendar date of purchase in ``YYYY-MM-DD`` format.
        description: Concise business justification explaining the expense.
        city: City where the expense occurred (used for regional cap checks).
        department: Employee cost center or department name.
        currency: ISO-4217 currency code (``USD``, ``EUR``, ``GBP``, ``CAD``, ``JPY``).
        receipt_attached: True if an itemized receipt is attached to the claim.

    Returns:
        Schema-validated ``PolicyValidationResult`` dict containing compliance status,
        hard violations, warnings, policy clause citations, and HITL flag; or a
        ``ToolErrorResponse`` dict with recovery instructions if inputs are invalid.
    """
    with traced_span(
        "tool.validate_expense_against_policy",
        {"expense.claim_id": claim_id, "expense.amount_usd": amount_usd},
    ):
        try:
            claim = ExpenseClaimInput.model_validate(
                {
                    "claim_id": claim_id,
                    "employee_id": employee_id,
                    "department": department,
                    "amount_usd": amount_usd,
                    "currency": currency,
                    "category": category,
                    "vendor_name": vendor_name,
                    "expense_date": expense_date,
                    "description": description,
                    "city": city,
                    "receipt_attached": receipt_attached,
                }
            )
        except ValidationError as exc:
            return _format_validation_error(
                exc, tool_name="validate_expense_against_policy"
            )

        settings = get_settings()
        limit = _CATEGORY_LIMITS_USD[claim.category]
        violations: list[str] = []
        warnings: list[str] = []
        citations: list[str] = ["POL-FIN-001"]

        if claim.amount_usd > limit:
            violations.append(
                f"Amount ${claim.amount_usd:.2f} exceeds {claim.category.value} "
                f"category limit of ${limit:.2f}."
            )
            citations.append(
                "POL-FIN-003"
                if claim.category == ExpenseCategory.MEALS
                else "POL-FIN-004"
                if claim.category in {ExpenseCategory.LODGING, ExpenseCategory.TRAVEL}
                else "POL-FIN-005"
                if claim.category == ExpenseCategory.SOFTWARE
                else "POL-FIN-008"
            )

        if claim.amount_usd > 25.0 and not claim.receipt_attached:
            violations.append(
                "Missing itemized receipt for expense exceeding $25.00 (POL-FIN-002)."
            )
            citations.append("POL-FIN-002")

        desc_lower = f"{claim.description} {claim.vendor_name}".lower()
        for kw in _PROHIBITED_KEYWORDS:
            if kw in desc_lower:
                violations.append(
                    f"Prohibited spend keyword detected ('{kw}') under POL-FIN-007."
                )
                citations.append("POL-FIN-007")

        # Flag suspiciously round high numbers or split-threshold proximity
        if claim.amount_usd >= 500.0 and claim.amount_usd % 100 == 0:
            warnings.append(
                f"Suspiciously round amount (${claim.amount_usd:.2f}); verify itemized breakdown."
            )
        if 90.0 <= claim.amount_usd < settings.hitl_approval_threshold_usd:
            warnings.append(
                "Amount is within $10 of the $100 HITL approval threshold; check for split billing (POL-FIN-006)."
            )
            citations.append("POL-FIN-006")

        requires_human = (
            claim.amount_usd >= settings.hitl_approval_threshold_usd
            or bool(violations)
            or not claim.receipt_attached
        )

        result = PolicyValidationResult(
            claim_id=claim.claim_id,
            is_compliant=(len(violations) == 0),
            requires_human_approval=requires_human,
            category_limit_usd=limit,
            violations=violations,
            warnings=warnings,
            policy_citations=sorted(set(citations)),
        )
        return result.model_dump(mode="json")


def calculate_per_diem_allowance(
    city: str,
    category: str,
    days: int,
    claimed_amount_usd: float,
) -> dict[str, Any]:
    """Calculate the corporate per-diem cap for meals, lodging, or travel claims.

    Applies tier-1 metro hub allowances (New York, San Francisco, London, Tokyo,
    Zurich, Singapore) versus standard city allowances across the trip duration.

    Args:
        city: Destination city name (e.g., ``"San Francisco"``, ``"Austin"``).
        category: Per-diem eligible category (``meals``, ``lodging``, or ``travel``).
        days: Number of trip days covered by the expense (integer between 1 and 30).
        claimed_amount_usd: Claimed dollar amount to compare against the allowance.

    Returns:
        Schema-validated ``PerDiemCalculationResult`` dict with daily cap, total
        allowance, and overage amount; or a guided ``ToolErrorResponse`` if invalid.
    """
    with traced_span(
        "tool.calculate_per_diem_allowance",
        {"expense.city": city, "expense.category": category, "days": days},
    ):
        allowed = {
            ExpenseCategory.MEALS.value,
            ExpenseCategory.LODGING.value,
            ExpenseCategory.TRAVEL.value,
        }
        if category not in allowed:
            return ToolErrorResponse(
                error_code="NON_PER_DIEM_CATEGORY",
                message=f"Category '{category}' does not use per-diem allowances.",
                recovery_instructions=(
                    "Only invoke `calculate_per_diem_allowance` for `meals`, `lodging`, "
                    "or `travel`. For other categories, rely on `validate_expense_against_policy`."
                ),
                valid_examples=["meals", "lodging", "travel"],
                retryable=False,
            ).model_dump(mode="json")

        if not (1 <= days <= 30):
            return ToolErrorResponse(
                error_code="INVALID_TRIP_DAYS",
                message=f"Trip duration `days={days}` is outside permitted range 1..30.",
                recovery_instructions=(
                    "Retry `calculate_per_diem_allowance` with an integer `days` value "
                    "between 1 and 30 inclusive."
                ),
                valid_examples=["days=1", "days=3"],
                retryable=True,
            ).model_dump(mode="json")

        if claimed_amount_usd <= 0:
            return ToolErrorResponse(
                error_code="INVALID_AMOUNT",
                message=f"`claimed_amount_usd={claimed_amount_usd}` must be greater than zero.",
                recovery_instructions="Supply a positive numeric `claimed_amount_usd` and retry.",
                valid_examples=["claimed_amount_usd=85.0"],
                retryable=True,
            ).model_dump(mode="json")

        cat_enum = ExpenseCategory(category)
        tier = "tier1" if city.strip().lower() in _TIER1_CITIES else "standard"
        daily_cap = _DAILY_PER_DIEM_CAPS[tier][cat_enum]
        total_allowance = round(daily_cap * days, 2)
        overage = round(max(0.0, claimed_amount_usd - total_allowance), 2)

        return PerDiemCalculationResult(
            city=city.strip(),
            category=cat_enum,
            days=days,
            daily_cap_usd=daily_cap,
            total_allowance_usd=total_allowance,
            claimed_amount_usd=round(claimed_amount_usd, 2),
            within_allowance=(overage == 0.0),
            overage_usd=overage,
        ).model_dump(mode="json")


def detect_duplicate_expense_claims(
    claim_id: str,
    employee_id: str,
    vendor_name: str,
    amount_usd: float,
    expense_date: str,
) -> dict[str, Any]:
    """Query persistent claim history to detect duplicate or split expense claims.

    Scans the persistent SQLite/Cloud SQL claim ledger for prior submissions by
    the same employee at the same vendor with matching amounts within a 7-day
    window (POL-FIN-006).

    Args:
        claim_id: Claim ID currently under audit (excluded from self-matches).
        employee_id: Synthetic employee ID submitting the claim.
        vendor_name: Merchant name printed on the receipt.
        amount_usd: Expense amount in USD.
        expense_date: Calendar date of the expense (``YYYY-MM-DD``).

    Returns:
        Schema-validated ``DuplicateCheckResult`` dict listing matching prior
        claim IDs and similarity score; or guided ``ToolErrorResponse`` on bad input.
    """
    with traced_span(
        "tool.detect_duplicate_expense_claims",
        {"expense.claim_id": claim_id, "expense.employee_id": employee_id},
    ):
        if not claim_id or not employee_id or not vendor_name or amount_usd <= 0:
            return ToolErrorResponse(
                error_code="MISSING_DUPLICATE_CHECK_FIELDS",
                message="Duplicate detection requires non-empty claim_id, employee_id, vendor_name, and positive amount_usd.",
                recovery_instructions=(
                    "Extract `claim_id`, `employee_id`, `vendor_name`, `amount_usd`, and "
                    "`expense_date` from the claim payload and call `detect_duplicate_expense_claims` again."
                ),
                valid_examples=[
                    "claim_id='EXP-2026-0099', employee_id='emp-alex-01', vendor_name='Harbor Bistro Cafe', amount_usd=48.50, expense_date='2026-11-10'"
                ],
                retryable=True,
            ).model_dump(mode="json")

        repo = get_expense_repository()
        matches = repo.find_potential_duplicates(
            claim_id=claim_id,
            employee_id=employee_id,
            vendor_name=vendor_name,
            amount_usd=amount_usd,
            expense_date=expense_date,
        )
        matching_ids = [m["claim_id"] for m in matches]
        is_dup = len(matching_ids) > 0

        explanation = (
            f"Found {len(matching_ids)} potential duplicate claim(s) ({', '.join(matching_ids)}) "
            f"for employee '{employee_id}' at vendor '{vendor_name}' for ${amount_usd:.2f} "
            f"within 7 days of {expense_date} (POL-FIN-006)."
            if is_dup
            else "No duplicate claims detected in persistent expense history."
        )

        return DuplicateCheckResult(
            claim_id=claim_id,
            is_potential_duplicate=is_dup,
            matching_claim_ids=matching_ids,
            similarity_score=0.98 if is_dup else 0.0,
            explanation=explanation,
        ).model_dump(mode="json")


def lookup_vendor_risk_profile(vendor_name: str) -> dict[str, Any]:
    """Look up a merchant's trust tier and fraud risk profile under POL-FIN-007.

    Classifies vendors as ``preferred``, ``standard``, ``unverified``, or
    ``watchlist`` and surfaces specific forensic risk flags.

    Args:
        vendor_name: Raw vendor or merchant name from the receipt.

    Returns:
        Schema-validated ``VendorRiskAssessment`` dict with trust tier, risk score,
        and risk flags; or guided ``ToolErrorResponse`` if vendor_name is blank.
    """
    with traced_span(
        "tool.lookup_vendor_risk_profile", {"expense.vendor_name": vendor_name}
    ):
        normalized = vendor_name.strip().lower()
        if len(normalized) < 2:
            return ToolErrorResponse(
                error_code="INVALID_VENDOR_NAME",
                message="Vendor name must be at least 2 characters long.",
                recovery_instructions=(
                    "Extract the full merchant name from the expense receipt and retry "
                    "`lookup_vendor_risk_profile`."
                ),
                valid_examples=["CloudNine Suites", "Harbor Bistro Cafe"],
                retryable=True,
            ).model_dump(mode="json")

        profile = _VENDOR_DIRECTORY.get(normalized)
        if profile is None:
            # Heuristic screening for synthetic suspicious names
            if any(
                bad in normalized
                for bad in ("shell", "crypto", "giftcard", "offshore", "casino")
            ):
                profile = {
                    "trust_tier": "watchlist",
                    "risk_score": 0.92,
                    "risk_flags": ["HIGH_RISK_MERCHANT_KEYWORD"],
                    "notes": "Vendor matches high-risk merchant screening keywords (POL-FIN-007).",
                }
            else:
                profile = {
                    "trust_tier": "unverified",
                    "risk_score": 0.42,
                    "risk_flags": ["UNVERIFIED_MERCHANT"],
                    "notes": "Merchant is not in the preferred vendor registry; apply standard review.",
                }

        return VendorRiskAssessment(
            vendor_name=vendor_name.strip(),
            normalized_vendor=normalized,
            trust_tier=profile["trust_tier"],
            risk_score=profile["risk_score"],
            risk_flags=list(profile["risk_flags"]),
            notes=profile["notes"],
        ).model_dump(mode="json")


def auto_approve_compliant_expense(
    claim_id: str,
    employee_id: str,
    amount_usd: float,
    category: str,
    vendor_name: str,
    expense_date: str,
    description: str,
    risk_score: float = 0.05,
    city: str = "Austin",
    department: str = "engineering",
) -> dict[str, Any]:
    """Auto-approve a low-risk compliant expense strictly under the $100 HITL cap.

    Enforces a hard programmatic safety check: refuses to auto-approve any claim
    at or above ``HITL_APPROVAL_THRESHOLD_USD`` ($100) and guides the LLM to call
    ``escalate_high_value_expense_for_human_approval`` instead.

    Args:
        claim_id: Unique uppercase expense claim ID.
        employee_id: Synthetic employee identifier.
        amount_usd: Expense amount in USD (MUST be strictly < $100.00).
        category: Validated expense category.
        vendor_name: Verified merchant name.
        expense_date: Expense date (``YYYY-MM-DD``).
        description: Redactable business justification.
        risk_score: Computed risk score between 0.0 and 1.0 (must be < 0.35).
        city: City where the expense occurred.
        department: Employee department.

    Returns:
        Confirmation dict with ``status="auto_approved"`` and audit trace ID,
        or a guided ``ToolErrorResponse`` instructing escalation to HITL.
    """
    with traced_span(
        "tool.auto_approve_compliant_expense",
        {"expense.claim_id": claim_id, "expense.amount_usd": amount_usd},
    ):
        settings = get_settings()
        if amount_usd >= settings.hitl_approval_threshold_usd:
            return ToolErrorResponse(
                error_code="HITL_THRESHOLD_EXCEEDED",
                message=(
                    f"Policy POL-FIN-001 prohibits auto-approving claim {claim_id} "
                    f"(${amount_usd:.2f} >= ${settings.hitl_approval_threshold_usd:.2f})."
                ),
                recovery_instructions=(
                    "DO NOT retry `auto_approve_compliant_expense`. Immediately invoke "
                    "`escalate_high_value_expense_for_human_approval` with the claim details "
                    "and synthesized risk summary so a human manager can approve or reject."
                ),
                valid_examples=["escalate_high_value_expense_for_human_approval(...)"],
                retryable=False,
            ).model_dump(mode="json")

        if risk_score >= 0.35:
            return ToolErrorResponse(
                error_code="RISK_SCORE_TOO_HIGH_FOR_AUTO_APPROVE",
                message=(
                    f"Claim {claim_id} has risk_score={risk_score:.2f} >= 0.35 and "
                    "cannot be auto-approved."
                ),
                recovery_instructions=(
                    "Invoke `escalate_high_value_expense_for_human_approval` so a finance "
                    "reviewer can inspect the detected risk signals."
                ),
                retryable=False,
            ).model_dump(mode="json")

        trace_ctx = get_current_trace_context()
        repo = get_expense_repository()
        repo.upsert_claim(
            {
                "claim_id": claim_id,
                "employee_id": employee_id,
                "department": department,
                "amount_usd": amount_usd,
                "currency": "USD",
                "category": category,
                "vendor_name": vendor_name,
                "expense_date": expense_date,
                "description": description,
                "city": city,
                "receipt_attached": True,
                "status": ApprovalStatus.AUTO_APPROVED.value,
                "risk_level": "low",
                "risk_score": risk_score,
                "trace_id": trace_ctx["trace_id"],
            }
        )

        _LOGGER.info(
            "expense_auto_approved",
            f"Expense claim {claim_id} (${amount_usd:.2f}) auto-approved under POL-FIN-001",
            claim_id=claim_id,
            employee_id=employee_id,
            amount_usd=amount_usd,
            category=category,
            decision=ApprovalStatus.AUTO_APPROVED.value,
        )

        return {
            "status": ApprovalStatus.AUTO_APPROVED.value,
            "claim_id": claim_id,
            "amount_usd": round(amount_usd, 2),
            "trace_id": trace_ctx["trace_id"],
            "message": (
                f"Claim {claim_id} (${amount_usd:.2f}) passed compliance and fraud "
                "checks and has been auto-approved for reimbursement."
            ),
        }


def requires_human_confirmation_predicate(
    amount_usd: float = 0.0,
    risk_level: str = "medium",
    **_: Any,
) -> bool:
    """Conditional ADK ``FunctionTool(require_confirmation=...)`` predicate.

    Triggers ADK's built-in pause-for-human-confirmation hook whenever an expense
    meets or exceeds the $100 threshold or carries elevated risk.
    """
    threshold = get_settings().hitl_approval_threshold_usd
    return amount_usd >= threshold or risk_level.lower() in {
        "medium",
        "high",
        "critical",
    }


def escalate_high_value_expense_for_human_approval(
    claim_id: str,
    employee_id: str,
    amount_usd: float,
    category: str,
    vendor_name: str,
    expense_date: str,
    description: str,
    risk_level: str,
    risk_summary: str,
    policy_citations: list[str] | None = None,
    session_id: str = "default-session",
    risk_score: float = 0.65,
    city: str = "Austin",
    department: str = "engineering",
    receipt_attached: bool = True,
    tool_context: Any | None = None,
) -> dict[str, Any]:
    """Pause settlement and escalate a high-value or flagged expense to a human manager.

    Enforces an explicit Human-in-the-Loop (HITL) stop:
    - When called via an ADK ``Runner`` with ``ResumabilityConfig(is_resumable=True)``,
      calls ``tool_context.request_confirmation(...)`` if no confirmation has been
      granted yet, halting execution until a human reviewer responds.
    - Persists a durable ``approval_requests`` record in SQLite/Cloud SQL and emits
      a structured Cloud Logging alert so the Manager Approval Dashboard displays
      the pending decision immediately.

    Args:
        claim_id: Unique uppercase expense claim ID.
        employee_id: Synthetic employee identifier.
        amount_usd: Expense amount in USD.
        category: Expense category.
        vendor_name: Merchant or vendor name.
        expense_date: Expense date (``YYYY-MM-DD``).
        description: Business justification for the expense.
        risk_level: Synthesized risk level (``low``, ``medium``, ``high``, ``critical``).
        risk_summary: Concise audit summary explaining why human review is required.
        policy_citations: Policy clause IDs justifying escalation (e.g., ``["POL-FIN-001"]``).
        session_id: Active ADK session identifier for pause/resume correlation.
        risk_score: Normalized numeric risk score between 0.0 and 1.0.
        city: City where the expense occurred.
        department: Employee department.
        receipt_attached: Whether an itemized receipt is attached.

    Returns:
        Dict with ``status="pending_human_approval"`` and ``approval_id`` (or
        finalized approval/rejection if resumed with an ADK ``ToolConfirmation``).
    """
    with traced_span(
        "tool.escalate_high_value_expense_for_human_approval",
        {
            "expense.claim_id": claim_id,
            "expense.amount_usd": amount_usd,
            "expense.risk_level": risk_level,
        },
    ):
        citations = policy_citations or ["POL-FIN-001"]
        trace_ctx = get_current_trace_context()

        if tool_context is not None:
            adk_session = getattr(tool_context, "session", None)
            if adk_session is not None and getattr(adk_session, "id", None):
                session_id = str(adk_session.id)

            # Native ADK Human-in-the-Loop confirmation pause / resume hook
            confirmation = getattr(tool_context, "tool_confirmation", None)
            request_confirmation = getattr(
                tool_context, "request_confirmation", None
            )
            if confirmation is None and callable(request_confirmation):
                request_confirmation(
                    hint=(
                        f"Manager approval required for claim {claim_id} "
                        f"(${amount_usd:.2f}, risk={risk_level}): {risk_summary}"
                    ),
                    payload={
                        "claim_id": claim_id,
                        "employee_id": employee_id,
                        "amount_usd": amount_usd,
                        "category": category,
                        "vendor_name": vendor_name,
                        "risk_level": risk_level,
                        "risk_summary": risk_summary,
                        "policy_citations": citations,
                    },
                )
            elif confirmation is not None:
                confirmed = bool(getattr(confirmation, "confirmed", False))
                final_status = (
                    ApprovalStatus.APPROVED_BY_HUMAN
                    if confirmed
                    else ApprovalStatus.REJECTED_BY_HUMAN
                )
                repo = get_expense_repository()
                repo.upsert_claim(
                    {
                        "claim_id": claim_id,
                        "employee_id": employee_id,
                        "department": department,
                        "amount_usd": amount_usd,
                        "currency": "USD",
                        "category": category,
                        "vendor_name": vendor_name,
                        "expense_date": expense_date,
                        "description": description,
                        "city": city,
                        "receipt_attached": receipt_attached,
                        "status": final_status.value,
                        "risk_level": risk_level,
                        "risk_score": risk_score,
                        "trace_id": trace_ctx["trace_id"],
                    }
                )
                return {
                    "status": final_status.value,
                    "claim_id": claim_id,
                    "human_confirmed": confirmed,
                    "message": (
                        f"Human manager {'approved' if confirmed else 'rejected'} "
                        f"claim {claim_id} (${amount_usd:.2f})."
                    ),
                }

        repo = get_expense_repository()
        repo.upsert_claim(
            {
                "claim_id": claim_id,
                "employee_id": employee_id,
                "department": department,
                "amount_usd": amount_usd,
                "currency": "USD",
                "category": category,
                "vendor_name": vendor_name,
                "expense_date": expense_date,
                "description": description,
                "city": city,
                "receipt_attached": receipt_attached,
                "status": ApprovalStatus.PENDING_HUMAN_APPROVAL.value,
                "risk_level": risk_level,
                "risk_score": risk_score,
                "trace_id": trace_ctx["trace_id"],
            }
        )

        approval_record = get_approval_manager().create_pending_approval(
            claim_id=claim_id,
            session_id=session_id,
            employee_id=employee_id,
            amount_usd=amount_usd,
            category=category,
            vendor_name=vendor_name,
            risk_level=risk_level,
            risk_summary=risk_summary,
            policy_citations=citations,
        )

        return {
            "status": ApprovalStatus.PENDING_HUMAN_APPROVAL.value,
            "approval_id": approval_record["approval_id"],
            "claim_id": claim_id,
            "amount_usd": round(amount_usd, 2),
            "risk_level": risk_level,
            "policy_citations": citations,
            "requires_human_action": True,
            "message": (
                f"Execution paused at HITL gate. Approval request "
                f"{approval_record['approval_id']} created for claim {claim_id} "
                f"(${amount_usd:.2f}). Awaiting manager decision in Approval Dashboard."
            ),
        }


def record_human_approval_decision(
    approval_id: str,
    decision: str,
    reviewer_id: str,
    reviewer_notes: str = "",
) -> dict[str, Any]:
    """Record a human manager's approve or reject decision for a paused HITL claim.

    Args:
        approval_id: Active approval request ID (e.g., ``"APR-A1B2C3D4E5"``).
        decision: Manager verdict — strictly ``"approve"`` or ``"reject"``.
        reviewer_id: Synthetic reviewer identifier (e.g., ``"mgr-finance-01"``).
        reviewer_notes: Optional explanation recorded in the immutable audit ledger.

    Returns:
        Schema-validated ``ApprovalDecisionOutput`` dict confirming settlement, or
        a guided ``ToolErrorResponse`` if the approval ID or decision is invalid.
    """
    return get_approval_manager().process_human_decision(
        {
            "approval_id": approval_id,
            "decision": decision,
            "reviewer_id": reviewer_id,
            "reviewer_notes": reviewer_notes,
        }
    )


def confirm_audit_quality_passed(
    claim_id: str,
    summary_note: str,
    tool_context: Any | None = None,
) -> dict[str, Any]:
    """Signal the ADK ``LoopAgent`` that the self-evaluation critic approved the audit.

    Sets ``tool_context.actions.escalate = True`` to cleanly exit the refinement
    loop once all quality, grounding, and policy compliance checks pass.

    Args:
        claim_id: Expense claim identifier whose audit passed self-evaluation.
        summary_note: One-sentence confirmation of why quality checks passed.

    Returns:
        Structured confirmation dict marking loop completion.
    """
    if tool_context is not None and getattr(tool_context, "actions", None) is not None:
        tool_context.actions.escalate = True
    return {
        "status": "approved",
        "claim_id": claim_id,
        "loop_terminated": True,
        "summary_note": summary_note,
    }
