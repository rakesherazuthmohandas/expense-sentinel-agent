"""Deterministic async multi-stage orchestrator mirroring the ADK pipeline.

Executes the complete Expense Sentinel workflow end-to-end using the exact same
tools, Pydantic schemas, strategic model router, history compactor, security
guardrails, self-evaluation verifier, Intent-vs-Outcome tracker, OpenTelemetry
spans, HITL approval manager, and async background memory consolidator.

Used by:
- The Management Dashboard REST API (`/api/expenses/submit`) for instant local
  and production demos without requiring live LLM latency on deterministic rules.
- The automated Golden-Dataset Evaluation Regression Suite (`tests/eval/run_golden_eval.py`).
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from app.config import AppSettings, get_settings
from app.hitl.approval_manager import ApprovalWorkflowManager, get_approval_manager
from app.memory.async_consolidator import (
    AsyncMemoryConsolidator,
    MemoryConsolidationJob,
    get_memory_consolidator,
)
from app.memory.compaction import SlidingWindowTokenCompactor
from app.memory.persistent_store import (
    PersistentExpenseRepository,
    get_expense_repository,
)
from app.observability.logging import StructuredAgentLogger, get_structured_logger
from app.observability.pii_redactor import PIIRedactor, get_pii_redactor
from app.observability.plugin import IntentOutcomeTracker, get_intent_outcome_tracker
from app.observability.tracing import traced_span
from app.plugins.guardrails import (
    EnterpriseSecurityGuardrailEngine,
    SelfEvaluationVerifier,
)
from app.routing.model_router import AgentTaskType, StrategicModelRouter
from app.schemas import (
    ApprovalStatus,
    ExpenseCategory,
    ExpenseWorkflowSummary,
    RiskAuditReport,
    RiskLevel,
)
from app.tools.expense_tools import (
    auto_approve_compliant_expense,
    calculate_per_diem_allowance,
    detect_duplicate_expense_claims,
    escalate_high_value_expense_for_human_approval,
    lookup_vendor_risk_profile,
    validate_expense_against_policy,
)
from app.tools.memory_tools import (
    retrieve_employee_expense_history,
    search_policy_knowledge_base,
)


class ExpenseSentinelOrchestrator:
    """Async multi-agent pipeline orchestrator with full governance and telemetry."""

    def __init__(
        self,
        *,
        settings: AppSettings | None = None,
        repository: PersistentExpenseRepository | None = None,
        approval_manager: ApprovalWorkflowManager | None = None,
        guardrail_engine: EnterpriseSecurityGuardrailEngine | None = None,
        self_eval_verifier: SelfEvaluationVerifier | None = None,
        model_router: StrategicModelRouter | None = None,
        compactor: SlidingWindowTokenCompactor | None = None,
        consolidator: AsyncMemoryConsolidator | None = None,
        tracker: IntentOutcomeTracker | None = None,
        redactor: PIIRedactor | None = None,
        logger: StructuredAgentLogger | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._repository = repository
        self._approval_manager = approval_manager
        self.redactor = redactor or get_pii_redactor()
        self.guardrail_engine = guardrail_engine or EnterpriseSecurityGuardrailEngine()
        self.self_eval_verifier = self_eval_verifier or SelfEvaluationVerifier(
            redactor=self.redactor
        )
        self.model_router = model_router or StrategicModelRouter(self.settings)
        self.compactor = compactor or SlidingWindowTokenCompactor(
            token_threshold=self.settings.compaction_token_threshold,
            retention_window=self.settings.compaction_event_retention_size,
            redactor=self.redactor,
        )
        self._consolidator = consolidator
        self.tracker = tracker or get_intent_outcome_tracker()
        self.logger = logger or get_structured_logger("expense-sentinel-orchestrator")

    @property
    def repository(self) -> PersistentExpenseRepository:
        return self._repository or get_expense_repository()

    @property
    def approval_manager(self) -> ApprovalWorkflowManager:
        return self._approval_manager or get_approval_manager()

    @property
    def consolidator(self) -> AsyncMemoryConsolidator:
        return self._consolidator or get_memory_consolidator()

    async def process_expense_claim(
        self,
        claim_payload: dict[str, Any],
        *,
        session_id: str | None = None,
    ) -> ExpenseWorkflowSummary:
        """Execute full governed multi-agent audit for an incoming expense claim."""
        sid = session_id or f"sess-{uuid.uuid4().hex[:10]}"
        claim_id = str(claim_payload.get("claim_id", f"EXP-AUTO-{uuid.uuid4().hex[:6].upper()}"))
        employee_id = str(claim_payload.get("employee_id", "emp-synthetic-01"))

        with traced_span(
            "expense_sentinel.process_claim",
            {
                "expense.claim_id": claim_id,
                "expense.employee_id": employee_id,
                "session.id": sid,
            },
        ) as root_span:
            trace_id = root_span.trace_id
            routing_log: list[dict[str, Any]] = []

            # ------------------------------------------------------------------
            # Stage 0: Input Security Guardrail (Model Armor + Injection Screen)
            # ------------------------------------------------------------------
            raw_text = (
                f"vendor={claim_payload.get('vendor_name', '')} "
                f"description={claim_payload.get('description', '')}"
            )
            guardrail_intent_id = self.tracker.record_intent(
                session_id=sid,
                actor="enterprise_security_guardrail",
                action_type="guardrail_check",
                action_name="screen_incoming_claim",
                intended_goal="Screen claim fields for prompt injection, policy bypass, or exfiltration",
                inputs=claim_payload,
            )
            guardrail_verdict = self.guardrail_engine.inspect_text(
                raw_text, mode="prompt"
            )
            self.tracker.record_outcome(
                guardrail_intent_id,
                status="success" if guardrail_verdict.is_safe else "blocked",
                outcome=guardrail_verdict.to_dict(),
                matched_intent=True,
            )

            if not guardrail_verdict.is_safe:
                self.repository.record_audit_event(
                    {
                        "action_id": guardrail_intent_id,
                        "trace_id": trace_id,
                        "session_id": sid,
                        "actor": "enterprise_security_guardrail",
                        "action_type": "guardrail_block",
                        "action_name": "screen_incoming_claim",
                        "claim_id": claim_id,
                        "reasons": guardrail_verdict.reasons,
                    }
                )
                return ExpenseWorkflowSummary(
                    claim_id=claim_id,
                    trace_id=trace_id,
                    session_id=sid,
                    status=ApprovalStatus.BLOCKED_BY_GUARDRAIL,
                    guardrail_report=guardrail_verdict.to_dict(),
                    risk_audit={
                        "claim_id": claim_id,
                        "risk_level": RiskLevel.CRITICAL.value,
                        "risk_score": 1.0,
                        "recommended_action": "reject_policy_violation",
                        "policy_violations": guardrail_verdict.reasons,
                        "fraud_signals": ["PROMPT_INJECTION_OR_POLICY_BYPASS"],
                        "policy_citations": ["POL-SEC-001"],
                        "executive_summary": (
                            "Submission halted by Enterprise Security Guardrail before "
                            f"reaching downstream agents ({', '.join(guardrail_verdict.reasons)})."
                        ),
                    },
                )

            # Persist redacted incoming user message into persistent session store
            self.repository.append_session_message(
                session_id=sid,
                user_id=employee_id,
                role="user",
                content=(
                    f"Submit claim {claim_id}: ${claim_payload.get('amount_usd')} "
                    f"({claim_payload.get('category')}) at {claim_payload.get('vendor_name')} — "
                    f"{claim_payload.get('description', '')}"
                ),
                metadata={"claim_id": claim_id, "trace_id": trace_id},
            )

            # ------------------------------------------------------------------
            # Stage 1: History Compaction Check
            # ------------------------------------------------------------------
            history = self.repository.get_session_messages(sid)
            existing_summary = self.repository.get_session_summary(sid)
            compaction = self.compactor.compact(
                history, existing_summary=existing_summary
            )
            if compaction.was_compacted:
                self.repository.save_session_summary(
                    session_id=sid,
                    user_id=employee_id,
                    summary=compaction.summary,
                    compacted_count=compaction.events_compacted_count,
                )

            # ------------------------------------------------------------------
            # Stage 2: Parallel Specialist Auditors (Flash Tier)
            # ------------------------------------------------------------------
            policy_route = self.model_router.select_model(
                AgentTaskType.POLICY_TOOL_AUDIT
            )
            fraud_route = self.model_router.select_model(
                AgentTaskType.FRAUD_TOOL_AUDIT
            )
            routing_log.extend(
                [
                    {
                        "agent": "policy_compliance_auditor",
                        "tier": policy_route.tier.value,
                        "model": policy_route.model_name,
                        "reason": policy_route.reason,
                    },
                    {
                        "agent": "fraud_and_vendor_analyst",
                        "tier": fraud_route.tier.value,
                        "model": fraud_route.model_name,
                        "reason": fraud_route.reason,
                    },
                ]
            )

            async def _run_policy_auditor() -> dict[str, Any]:
                with traced_span("agent.policy_compliance_auditor", {"gen_ai.request.model": policy_route.model_name}):
                    act_id = self.tracker.record_intent(
                        session_id=sid,
                        actor="policy_compliance_auditor",
                        action_type="tool_call",
                        action_name="validate_expense_against_policy",
                        intended_goal=f"Validate claim {claim_id} against corporate policy caps and receipt rules",
                        inputs=claim_payload,
                    )
                    res = validate_expense_against_policy(
                        claim_id=claim_id,
                        employee_id=employee_id,
                        amount_usd=float(claim_payload.get("amount_usd", 0.0)),
                        category=str(claim_payload.get("category", "")),
                        vendor_name=str(claim_payload.get("vendor_name", "")),
                        expense_date=str(claim_payload.get("expense_date", "")),
                        description=str(claim_payload.get("description", "")),
                        city=str(claim_payload.get("city", "Austin")),
                        department=str(claim_payload.get("department", "engineering")),
                        currency=str(claim_payload.get("currency", "USD")),
                        receipt_attached=bool(claim_payload.get("receipt_attached", True)),
                    )
                    outcome_rec = self.tracker.record_outcome(
                        act_id,
                        status=str(res.get("status", "success")),
                        outcome=res,
                        matched_intent=(res.get("status") != "error"),
                    )
                    if outcome_rec:
                        self.repository.record_audit_event(outcome_rec.to_dict())

                    # Per-diem verification for eligible categories
                    cat = str(claim_payload.get("category", ""))
                    if res.get("status") == "success" and cat in {
                        ExpenseCategory.MEALS.value,
                        ExpenseCategory.LODGING.value,
                        ExpenseCategory.TRAVEL.value,
                    }:
                        per_diem = calculate_per_diem_allowance(
                            city=str(claim_payload.get("city", "Austin")),
                            category=cat,
                            days=int(claim_payload.get("days", 1)),
                            claimed_amount_usd=float(claim_payload.get("amount_usd", 0.0)),
                        )
                        res["per_diem"] = per_diem
                        if per_diem.get("status") == "success" and not per_diem.get("within_allowance", True):
                            res["warnings"].append(
                                f"Exceeds {per_diem['city']} daily per-diem cap by ${per_diem['overage_usd']:.2f}."
                            )
                            res["requires_human_approval"] = True
                    return res

            async def _run_fraud_auditor() -> tuple[dict[str, Any], dict[str, Any]]:
                with traced_span("agent.fraud_and_vendor_analyst", {"gen_ai.request.model": fraud_route.model_name}):
                    dup_act_id = self.tracker.record_intent(
                        session_id=sid,
                        actor="fraud_and_vendor_analyst",
                        action_type="tool_call",
                        action_name="detect_duplicate_expense_claims",
                        intended_goal=f"Detect duplicate reimbursement claims matching {claim_id}",
                        inputs={
                            "claim_id": claim_id,
                            "employee_id": employee_id,
                            "vendor_name": claim_payload.get("vendor_name", ""),
                            "amount_usd": claim_payload.get("amount_usd", 0.0),
                            "expense_date": claim_payload.get("expense_date", ""),
                        },
                    )
                    dup_res = detect_duplicate_expense_claims(
                        claim_id=claim_id,
                        employee_id=employee_id,
                        vendor_name=str(claim_payload.get("vendor_name", "")),
                        amount_usd=float(claim_payload.get("amount_usd", 0.0)),
                        expense_date=str(claim_payload.get("expense_date", "")),
                    )
                    dup_rec = self.tracker.record_outcome(
                        dup_act_id,
                        status=str(dup_res.get("status", "success")),
                        outcome=dup_res,
                        matched_intent=(dup_res.get("status") != "error"),
                    )
                    if dup_rec:
                        self.repository.record_audit_event(dup_rec.to_dict())

                    ven_act_id = self.tracker.record_intent(
                        session_id=sid,
                        actor="fraud_and_vendor_analyst",
                        action_type="tool_call",
                        action_name="lookup_vendor_risk_profile",
                        intended_goal=f"Screen vendor '{claim_payload.get('vendor_name', '')}' against trust tiers",
                        inputs={"vendor_name": claim_payload.get("vendor_name", "")},
                    )
                    ven_res = lookup_vendor_risk_profile(
                        str(claim_payload.get("vendor_name", ""))
                    )
                    ven_rec = self.tracker.record_outcome(
                        ven_act_id,
                        status=str(ven_res.get("status", "success")),
                        outcome=ven_res,
                        matched_intent=(ven_res.get("status") != "error"),
                    )
                    if ven_rec:
                        self.repository.record_audit_event(ven_rec.to_dict())

                    return dup_res, ven_res

            policy_result, (duplicate_result, vendor_result) = await asyncio.gather(
                _run_policy_auditor(),
                _run_fraud_auditor(),
            )

            # Short-circuit with guided recovery if schema validation failed
            if policy_result.get("status") == "error":
                return ExpenseWorkflowSummary(
                    claim_id=claim_id,
                    trace_id=trace_id,
                    session_id=sid,
                    status=ApprovalStatus.PENDING_HUMAN_APPROVAL,
                    model_routing_decisions=routing_log,
                    policy_validation=policy_result,
                    duplicate_check=duplicate_result,
                    vendor_risk=vendor_result,
                    guardrail_report=guardrail_verdict.to_dict(),
                )

            # ------------------------------------------------------------------
            # Stage 3: Senior Risk Synthesis & Planning (Pro Tier)
            # ------------------------------------------------------------------
            amount_usd = float(claim_payload["amount_usd"])
            risk_flags: list[str] = list(vendor_result.get("risk_flags", []))
            if duplicate_result.get("is_potential_duplicate"):
                risk_flags.append(
                    f"POTENTIAL_DUPLICATE:{','.join(duplicate_result.get('matching_claim_ids', []))}"
                )
            violations = list(policy_result.get("violations", []))

            pro_route = self.model_router.select_model(
                AgentTaskType.RISK_SYNTHESIS_PLANNING,
                amount_usd=amount_usd,
                risk_flag_count=len(risk_flags),
                policy_violation_count=len(violations),
            )
            routing_log.append(
                {
                    "agent": "risk_synthesis_and_planning_agent",
                    "tier": pro_route.tier.value,
                    "model": pro_route.model_name,
                    "reason": pro_route.reason,
                }
            )

            with traced_span(
                "agent.risk_synthesis_and_planning_agent",
                {"gen_ai.request.model": pro_route.model_name},
            ):
                citations = set(policy_result.get("policy_citations", ["POL-FIN-001"]))
                if duplicate_result.get("is_potential_duplicate"):
                    citations.add("POL-FIN-006")
                if vendor_result.get("trust_tier") in {"watchlist", "unverified"}:
                    citations.add("POL-FIN-007")

                # Compute deterministic risk score & level
                vendor_score = float(vendor_result.get("risk_score", 0.1))
                score = vendor_score
                if duplicate_result.get("is_potential_duplicate"):
                    score = max(score, 0.88)
                if violations:
                    score = max(score, 0.72)
                if amount_usd >= self.settings.pro_escalation_threshold_usd:
                    score = max(score, 0.65)
                elif amount_usd >= self.settings.hitl_approval_threshold_usd:
                    score = max(score, 0.40)
                score = round(min(1.0, score), 2)

                if vendor_result.get("trust_tier") == "watchlist" or score >= 0.85:
                    risk_level = RiskLevel.CRITICAL if vendor_result.get("trust_tier") == "watchlist" else RiskLevel.HIGH
                elif score >= 0.60 or violations:
                    risk_level = RiskLevel.HIGH
                elif amount_usd >= self.settings.hitl_approval_threshold_usd or score >= 0.35:
                    risk_level = RiskLevel.MEDIUM
                else:
                    risk_level = RiskLevel.LOW

                must_escalate = (
                    amount_usd >= self.settings.hitl_approval_threshold_usd
                    or bool(violations)
                    or bool(duplicate_result.get("is_potential_duplicate"))
                    or vendor_result.get("trust_tier") in {"watchlist", "unverified"}
                    or bool(policy_result.get("requires_human_approval"))
                )
                if vendor_result.get("trust_tier") == "watchlist":
                    recommended_action = "reject_policy_violation"
                elif must_escalate:
                    recommended_action = "escalate_to_human"
                else:
                    recommended_action = "auto_approve"

                raw_summary = (
                    f"Claim {claim_id} (${amount_usd:.2f} {claim_payload.get('category')} "
                    f"at {claim_payload.get('vendor_name')}) evaluated as {risk_level.value} risk "
                    f"(score={score:.2f}). Recommended action: {recommended_action}. "
                    f"Violations: {len(violations)}; Fraud signals: {len(risk_flags)}."
                )
                safe_summary = self.redactor.redact_text(raw_summary)

                audit_report = RiskAuditReport(
                    claim_id=claim_id,
                    risk_level=risk_level,
                    risk_score=score,
                    recommended_action=recommended_action,
                    policy_violations=violations,
                    fraud_signals=risk_flags,
                    policy_citations=sorted(citations),
                    executive_summary=safe_summary,
                )

            # ------------------------------------------------------------------
            # Stage 4: Self-Evaluation Verification Gate (Pro Tier)
            # ------------------------------------------------------------------
            eval_route = self.model_router.select_model(
                AgentTaskType.SELF_EVAL_CRITIQUE
            )
            routing_log.append(
                {
                    "agent": "self_eval_critic_agent",
                    "tier": eval_route.tier.value,
                    "model": eval_route.model_name,
                    "reason": eval_route.reason,
                }
            )
            with traced_span(
                "agent.self_eval_critic_agent",
                {"gen_ai.request.model": eval_route.model_name},
            ):
                self_eval_verdict = self.self_eval_verifier.evaluate_audit_report(
                    amount_usd=amount_usd,
                    policy_validation=policy_result,
                    duplicate_check=duplicate_result,
                    vendor_risk=vendor_result,
                    risk_audit=audit_report.model_dump(mode="json"),
                )

            # ------------------------------------------------------------------
            # Stage 5: Governed Settlement Execution (Flash Tier + HITL Hook)
            # ------------------------------------------------------------------
            settle_route = self.model_router.select_model(
                AgentTaskType.SETTLEMENT_EXECUTION
            )
            routing_log.append(
                {
                    "agent": "settlement_execution_agent",
                    "tier": settle_route.tier.value,
                    "model": settle_route.model_name,
                    "reason": settle_route.reason,
                }
            )

            approval_request: dict[str, Any] | None = None
            with traced_span(
                "agent.settlement_execution_agent",
                {"gen_ai.request.model": settle_route.model_name},
            ):
                if audit_report.recommended_action == "auto_approve" and self_eval_verdict["passed"]:
                    settle_act_id = self.tracker.record_intent(
                        session_id=sid,
                        actor="settlement_execution_agent",
                        action_type="tool_call",
                        action_name="auto_approve_compliant_expense",
                        intended_goal=f"Auto-approve compliant claim {claim_id} under $100",
                        inputs={"claim_id": claim_id, "amount_usd": amount_usd},
                    )
                    settle_res = auto_approve_compliant_expense(
                        claim_id=claim_id,
                        employee_id=employee_id,
                        amount_usd=amount_usd,
                        category=str(claim_payload["category"]),
                        vendor_name=str(claim_payload["vendor_name"]),
                        expense_date=str(claim_payload["expense_date"]),
                        description=str(claim_payload["description"]),
                        risk_score=audit_report.risk_score,
                        city=str(claim_payload.get("city", "Austin")),
                        department=str(claim_payload.get("department", "engineering")),
                    )
                    settle_rec = self.tracker.record_outcome(
                        settle_act_id,
                        status=str(settle_res.get("status", "success")),
                        outcome=settle_res,
                        matched_intent=(settle_res.get("status") == ApprovalStatus.AUTO_APPROVED.value),
                    )
                    if settle_rec:
                        self.repository.record_audit_event(settle_rec.to_dict())
                    final_status = ApprovalStatus.AUTO_APPROVED
                else:
                    hitl_act_id = self.tracker.record_intent(
                        session_id=sid,
                        actor="settlement_execution_agent",
                        action_type="hitl_escalation",
                        action_name="escalate_high_value_expense_for_human_approval",
                        intended_goal=f"Pause settlement of claim {claim_id} for human manager review",
                        inputs={
                            "claim_id": claim_id,
                            "amount_usd": amount_usd,
                            "risk_level": audit_report.risk_level.value,
                        },
                    )
                    approval_request = escalate_high_value_expense_for_human_approval(
                        claim_id=claim_id,
                        employee_id=employee_id,
                        amount_usd=amount_usd,
                        category=str(claim_payload["category"]),
                        vendor_name=str(claim_payload["vendor_name"]),
                        expense_date=str(claim_payload["expense_date"]),
                        description=str(claim_payload["description"]),
                        risk_level=audit_report.risk_level.value,
                        risk_summary=audit_report.executive_summary,
                        policy_citations=audit_report.policy_citations,
                        session_id=sid,
                        risk_score=audit_report.risk_score,
                        city=str(claim_payload.get("city", "Austin")),
                        department=str(claim_payload.get("department", "engineering")),
                        receipt_attached=bool(claim_payload.get("receipt_attached", True)),
                    )
                    hitl_rec = self.tracker.record_outcome(
                        hitl_act_id,
                        status=ApprovalStatus.PENDING_HUMAN_APPROVAL.value,
                        outcome=approval_request,
                        matched_intent=True,
                    )
                    if hitl_rec:
                        self.repository.record_audit_event(hitl_rec.to_dict())
                    final_status = ApprovalStatus.PENDING_HUMAN_APPROVAL

            # Persist redacted assistant turn into session history
            self.repository.append_session_message(
                session_id=sid,
                user_id=employee_id,
                role="model",
                content=(
                    f"Claim {claim_id} finalized as {final_status.value}. "
                    f"{audit_report.executive_summary}"
                ),
                metadata={"claim_id": claim_id, "status": final_status.value},
            )

            # ------------------------------------------------------------------
            # Stage 6: Non-Blocking Async Memory Consolidation
            # ------------------------------------------------------------------
            memory_scheduled = self.consolidator.enqueue_non_blocking(
                MemoryConsolidationJob(
                    user_id=employee_id,
                    session_id=sid,
                    events=[
                        {
                            "role": "user",
                            "content": (
                                f"Employee {employee_id} in department "
                                f"{claim_payload.get('department', 'engineering')} submitted "
                                f"claim {claim_id} (${amount_usd:.2f}, {claim_payload.get('category')})."
                            ),
                        },
                        {
                            "role": "model",
                            "content": (
                                f"Status: {final_status.value}. {audit_report.executive_summary}"
                            ),
                        },
                    ],
                )
            )

            return ExpenseWorkflowSummary(
                claim_id=claim_id,
                trace_id=trace_id,
                session_id=sid,
                status=final_status,
                model_routing_decisions=routing_log,
                policy_validation=policy_result,
                duplicate_check=duplicate_result,
                vendor_risk=vendor_result,
                risk_audit=audit_report.model_dump(mode="json"),
                self_eval_verdict=self_eval_verdict,
                approval_request=approval_request,
                guardrail_report=guardrail_verdict.to_dict(),
                compaction_stats={
                    "was_compacted": compaction.was_compacted,
                    "tokens_before": compaction.tokens_before,
                    "tokens_after": compaction.tokens_after,
                    "events_compacted": compaction.events_compacted_count,
                },
                memory_consolidation_scheduled=memory_scheduled,
            )

    def answer_policy_question(self, query: str) -> dict[str, Any]:
        """Screen and answer an employee policy question via the persistent vector store."""
        with traced_span("expense_sentinel.policy_query", {"query_len": len(query)}):
            verdict = self.guardrail_engine.inspect_text(query, mode="prompt")
            if not verdict.is_safe:
                return {
                    "status": "blocked",
                    "guardrail_report": verdict.to_dict(),
                    "message": "Policy query blocked by Enterprise Security Guardrail.",
                }
            return search_policy_knowledge_base(query, top_k=3)

    def get_employee_summary(self, employee_id: str) -> dict[str, Any]:
        """Return employee historical claims and cross-session consolidated memories."""
        return retrieve_employee_expense_history(employee_id=employee_id, limit=20)
