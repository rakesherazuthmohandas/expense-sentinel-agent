"""Expense Sentinel Multi-Agent System built with Google ADK.

Architecture ("Slicing the Elephant" Enterprise Pattern):
    root_agent (expense_sentinel_agent — Flash Coordinator + PreloadMemoryTool)
      └── expense_audit_pipeline (SequentialAgent)
            ├── parallel_compliance_auditors (ParallelAgent)
            │     ├── policy_compliance_auditor (Flash — policy & per-diem tools)
            │     └── fraud_and_vendor_analyst  (Flash — duplicate & vendor tools)
            ├── risk_synthesis_and_planning_agent (Pro — structured RiskAuditReport)
            ├── audit_quality_refinement_loop (LoopAgent, max_iterations=2)
            │     ├── self_eval_critic_agent (Pro — grounding & compliance rubric)
            │     ├── audit_refiner_agent    (Flash — defect fix or exit signal)
            │     └── audit_approval_escalation_checker (Custom BaseAgent)
            └── settlement_execution_agent (Flash — Auto-Approve < $100 or HITL Pause >= $100)

App-Level Capabilities:
    - EventsCompactionConfig (token-budget compaction with Flash summarizer)
    - ContextCacheConfig (Vertex AI context caching)
    - ResumabilityConfig(is_resumable=True) (durable HITL pause/resume)
    - Runner-wide BasePlugins:
        1. EnterpriseSecurityGuardrailPlugin (Model Armor + injection/policy barrier)
        2. SelfEvaluationGuardrailPlugin (PII zero-leakage & output verifier)
        3. IntentOutcomeObservabilityPlugin (pre-action intent vs post-action outcome)
        4. BigQueryAgentAnalyticsPlugin (optional when GOOGLE_CLOUD_PROJECT is set)
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from typing import Any

from google.adk.agents import (
    Agent,
    BaseAgent,
    LoopAgent,
    ParallelAgent,
    SequentialAgent,
)
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.apps import App, ResumabilityConfig
from google.adk.events import Event, EventActions
from google.adk.tools import FunctionTool
from google.adk.tools.preload_memory_tool import PreloadMemoryTool
from google.genai import types as genai_types

from app.config import get_settings
from app.memory.async_consolidator import schedule_async_memory_consolidation
from app.memory.compaction import (
    build_adk_compaction_config,
    build_adk_context_cache_config,
)
from app.memory.persistent_store import get_expense_repository
from app.memory.vector_store import build_vertex_ai_search_tool
from app.observability.logging import get_structured_logger
from app.observability.plugin import IntentOutcomeObservabilityPlugin
from app.observability.tracing import setup_distributed_tracing
from app.plugins.guardrails import (
    EnterpriseSecurityGuardrailPlugin,
    SelfEvaluationGuardrailPlugin,
)
from app.prompts import (
    AUDIT_REFINER_INSTRUCTION,
    COORDINATOR_CONSTITUTION,
    FRAUD_ANALYST_INSTRUCTION,
    POLICY_AUDITOR_INSTRUCTION,
    RISK_SYNTHESIZER_INSTRUCTION,
    SELF_EVAL_CRITIC_INSTRUCTION,
    SETTLEMENT_AGENT_INSTRUCTION,
)
from app.routing.model_router import (
    AgentTaskType,
    StrategicModelRouter,
    build_adk_model,
)
from app.schemas import RiskAuditReport
from app.tools.expense_tools import (
    auto_approve_compliant_expense,
    calculate_per_diem_allowance,
    confirm_audit_quality_passed,
    detect_duplicate_expense_claims,
    escalate_high_value_expense_for_human_approval,
    lookup_vendor_risk_profile,
    record_human_approval_decision,
    requires_human_confirmation_predicate,
    validate_expense_against_policy,
)
from app.tools.memory_tools import (
    retrieve_employee_expense_history,
    search_policy_knowledge_base,
)

_LOGGER = get_structured_logger("expense-sentinel-agent")
_SETTINGS = get_settings()
_ROUTER = StrategicModelRouter(_SETTINGS)

# Initialize OpenTelemetry distributed tracing at module load
setup_distributed_tracing(
    service_name=_SETTINGS.service_name,
    enable_cloud_trace=_SETTINGS.enable_otel_cloud_trace,
)

# Preserve explicit default model reference for tooling compatibility
MODEL = _SETTINGS.fast_model


# ---------------------------------------------------------------------------
# Agent Lifecycle Callbacks (State Initialization & Dynamic Model Routing)
# ---------------------------------------------------------------------------


async def initialize_session_context(callback_context: CallbackContext) -> None:
    """Safely initialize all instruction template keys to prevent KeyError on turn 1."""
    state = callback_context.state
    state.setdefault("policy_version", "2026.1-Enterprise")
    state.setdefault(
        "hitl_threshold_usd", f"{_SETTINGS.hitl_approval_threshold_usd:.2f}"
    )
    state.setdefault("policy_audit_result", "Pending policy compliance audit.")
    state.setdefault("fraud_audit_result", "Pending fraud and vendor audit.")
    state.setdefault("risk_audit_report", "Pending risk synthesis.")
    state.setdefault("self_eval_critique", "Pending self-evaluation review.")

    if "employee_preferences" not in state:
        session = getattr(callback_context, "session", None)
        user_id = getattr(session, "user_id", "") if session else ""
        memories = (
            get_expense_repository().list_memories(user_id=user_id)
            if user_id
            else []
        )
        if memories:
            state["employee_preferences"] = "; ".join(
                f"[{m['topic']}] {m['fact']}" for m in memories[:3]
            )
        else:
            state["employee_preferences"] = (
                "No prior cross-session preferences recorded."
            )


async def dynamic_model_routing_callback(
    callback_context: CallbackContext,
    llm_request: Any,
) -> None:
    """Dynamically escalate model selection from Flash to Pro on complex high-risk turns."""
    state = callback_context.state
    amount = float(state.get("active_claim_amount_usd", 0.0) or 0.0)
    risk_flags = int(state.get("active_risk_flag_count", 0) or 0)
    violations = int(state.get("active_policy_violation_count", 0) or 0)

    decision = _ROUTER.select_model(
        AgentTaskType.TRIAGE_COORDINATOR,
        amount_usd=amount,
        risk_flag_count=risk_flags,
        policy_violation_count=violations,
    )
    if getattr(llm_request, "model", None) != decision.model_name:
        llm_request.model = decision.model_name
        _LOGGER.info(
            "strategic_model_routed",
            f"Routed invocation to {decision.tier.value} ({decision.model_name})",
            tier=decision.tier.value,
            model_name=decision.model_name,
            reason=decision.reason,
        )
    return None


# ---------------------------------------------------------------------------
# Custom BaseAgent: Self-Eval Loop Termination Checker
# ---------------------------------------------------------------------------


class AuditApprovalEscalationChecker(BaseAgent):
    """Terminates the self-evaluation ``LoopAgent`` as soon as SELF_EVAL_PASSED is emitted."""

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        critique = str(ctx.session.state.get("self_eval_critique", ""))
        if "SELF_EVAL_PASSED" in critique.upper():
            _LOGGER.info(
                "self_eval_loop_passed",
                "Self-evaluation critic approved audit report; escalating out of refinement loop.",
                session_id=ctx.session.id,
            )
            yield Event(author=self.name, actions=EventActions(escalate=True))
        else:
            yield Event(author=self.name)


# ---------------------------------------------------------------------------
# Specialist Sub-Agent Factories (No Shared Instances Across Parents)
# ---------------------------------------------------------------------------


def create_policy_compliance_auditor() -> Agent:
    """Flash-tier specialist validating corporate policy caps and per-diem rules."""
    routing = _ROUTER.select_model(AgentTaskType.POLICY_TOOL_AUDIT)
    return Agent(
        name="policy_compliance_auditor",
        model=build_adk_model(routing),
        description=(
            "Audits expense claims against corporate category caps, itemized receipt "
            "requirements, and city-specific per-diem policies."
        ),
        instruction=POLICY_AUDITOR_INSTRUCTION,
        generate_content_config=genai_types.GenerateContentConfig(
            temperature=routing.temperature,
        ),
        tools=[
            FunctionTool(validate_expense_against_policy),
            FunctionTool(calculate_per_diem_allowance),
            FunctionTool(search_policy_knowledge_base),
        ],
        output_key="policy_audit_result",
    )


def create_fraud_and_vendor_analyst() -> Agent:
    """Flash-tier specialist checking persistent history for duplicates and vendor risk."""
    routing = _ROUTER.select_model(AgentTaskType.FRAUD_TOOL_AUDIT)
    return Agent(
        name="fraud_and_vendor_analyst",
        model=build_adk_model(routing),
        description=(
            "Screens expense claims for duplicate submissions, split transactions, "
            "and unverified or watchlisted merchants."
        ),
        instruction=FRAUD_ANALYST_INSTRUCTION,
        generate_content_config=genai_types.GenerateContentConfig(
            temperature=routing.temperature,
        ),
        tools=[
            FunctionTool(detect_duplicate_expense_claims),
            FunctionTool(lookup_vendor_risk_profile),
            FunctionTool(retrieve_employee_expense_history),
        ],
        output_key="fraud_audit_result",
    )


def create_risk_synthesis_agent() -> Agent:
    """Pro-tier senior planner synthesizing parallel findings into strict ``RiskAuditReport``."""
    routing = _ROUTER.select_model(AgentTaskType.RISK_SYNTHESIS_PLANNING)
    return Agent(
        name="risk_synthesis_and_planning_agent",
        model=build_adk_model(routing),
        description=(
            "Synthesizes policy and fraud evidence into a schema-enforced RiskAuditReport."
        ),
        instruction=RISK_SYNTHESIZER_INSTRUCTION,
        generate_content_config=genai_types.GenerateContentConfig(
            temperature=routing.temperature,
        ),
        output_schema=RiskAuditReport,
        output_key="risk_audit_report",
    )


def create_self_eval_refinement_loop() -> LoopAgent:
    """Self-evaluation critic + refiner loop verifying grounding before settlement."""
    critic_routing = _ROUTER.select_model(AgentTaskType.SELF_EVAL_CRITIQUE)
    refiner_routing = _ROUTER.select_model(AgentTaskType.SETTLEMENT_EXECUTION)

    critic_agent = Agent(
        name="self_eval_critic_agent",
        model=build_adk_model(critic_routing),
        description="Critiques synthesized audit reports for compliance, grounding, and zero PII.",
        instruction=SELF_EVAL_CRITIC_INSTRUCTION,
        generate_content_config=genai_types.GenerateContentConfig(
            temperature=critic_routing.temperature,
        ),
        output_key="self_eval_critique",
    )

    refiner_agent = Agent(
        name="audit_refiner_agent",
        model=build_adk_model(refiner_routing),
        description="Addresses self-eval defects or confirms audit quality to exit the loop.",
        instruction=AUDIT_REFINER_INSTRUCTION,
        generate_content_config=genai_types.GenerateContentConfig(
            temperature=refiner_routing.temperature,
        ),
        tools=[FunctionTool(confirm_audit_quality_passed)],
        output_key="risk_audit_report",
    )

    escalation_checker = AuditApprovalEscalationChecker(
        name="audit_approval_escalation_checker"
    )

    return LoopAgent(
        name="audit_quality_refinement_loop",
        description="Iterative self-evaluation loop guaranteeing audit quality before settlement.",
        sub_agents=[critic_agent, refiner_agent, escalation_checker],
        max_iterations=2,
    )


def create_settlement_execution_agent() -> Agent:
    """Flash-tier executor enforcing HITL confirmation for high-stakes claims."""
    routing = _ROUTER.select_model(AgentTaskType.SETTLEMENT_EXECUTION)
    return Agent(
        name="settlement_execution_agent",
        model=build_adk_model(routing),
        description=(
            "Executes compliant auto-approval (< $100) or pauses at a mandatory "
            "Human-in-the-Loop approval gate (>= $100 or flagged)."
        ),
        instruction=SETTLEMENT_AGENT_INSTRUCTION,
        generate_content_config=genai_types.GenerateContentConfig(
            temperature=routing.temperature,
        ),
        tools=[
            FunctionTool(auto_approve_compliant_expense),
            FunctionTool(
                escalate_high_value_expense_for_human_approval,
                require_confirmation=requires_human_confirmation_predicate,
            ),
            FunctionTool(record_human_approval_decision),
        ],
        output_key="settlement_result",
    )


def create_expense_audit_pipeline() -> SequentialAgent:
    """Deterministic multi-stage pipeline: Parallel Audit -> Pro Synthesis -> Self-Eval -> Settlement."""
    parallel_auditors = ParallelAgent(
        name="parallel_compliance_auditors",
        description="Runs policy compliance and fraud/vendor risk audits concurrently.",
        sub_agents=[
            create_policy_compliance_auditor(),
            create_fraud_and_vendor_analyst(),
        ],
    )

    return SequentialAgent(
        name="expense_audit_pipeline",
        description=(
            "End-to-end governed expense audit pipeline executing parallel compliance/fraud "
            "checks, Pro-tier risk synthesis, self-evaluation quality loop, and HITL settlement."
        ),
        sub_agents=[
            parallel_auditors,
            create_risk_synthesis_agent(),
            create_self_eval_refinement_loop(),
            create_settlement_execution_agent(),
        ],
    )


def build_root_agent() -> Agent:
    """Construct the root coordinator agent (synced with ``agents-cli-manifest.yaml``)."""
    coordinator_routing = _ROUTER.select_model(AgentTaskType.TRIAGE_COORDINATOR)
    coordinator_tools: list[Any] = [
        PreloadMemoryTool(),
        FunctionTool(search_policy_knowledge_base),
        FunctionTool(retrieve_employee_expense_history),
        FunctionTool(record_human_approval_decision),
    ]
    vertex_search_tool = build_vertex_ai_search_tool(_SETTINGS)
    if vertex_search_tool is not None:
        coordinator_tools.append(vertex_search_tool)

    return Agent(
        # Must stay in sync with agents-cli-manifest.yaml (`root_agent_name`)
        name="expense_sentinel_agent",
        model=build_adk_model(coordinator_routing),
        description=(
            "Enterprise Expense Governance Coordinator routing policy inquiries and "
            "decomposing expense claim audits across specialist agents with HITL controls."
        ),
        instruction=COORDINATOR_CONSTITUTION,
        generate_content_config=genai_types.GenerateContentConfig(
            temperature=coordinator_routing.temperature,
        ),
        tools=coordinator_tools,
        sub_agents=[create_expense_audit_pipeline()],
        before_agent_callback=initialize_session_context,
        before_model_callback=dynamic_model_routing_callback,
        after_agent_callback=schedule_async_memory_consolidation,
    )


def _build_app_plugins() -> list[Any]:
    """Assemble runner-wide governance, self-eval, intent/outcome, and BQ analytics plugins."""
    plugins: list[Any] = [
        EnterpriseSecurityGuardrailPlugin(),
        SelfEvaluationGuardrailPlugin(),
        IntentOutcomeObservabilityPlugin(),
    ]

    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
    dataset_id = os.environ.get("BQ_ANALYTICS_DATASET_ID", "adk_agent_analytics")
    location = os.environ.get("GOOGLE_CLOUD_LOCATION", "us-central1")
    if project_id and os.environ.get("ENABLE_BQ_ANALYTICS", "true").lower() == "true":
        try:
            from google.adk.plugins.bigquery_agent_analytics_plugin import (
                BigQueryAgentAnalyticsPlugin,
                BigQueryLoggerConfig,
            )
            from google.cloud import bigquery

            bq = bigquery.Client(project=project_id)
            bq.create_dataset(f"{project_id}.{dataset_id}", exists_ok=True)
            plugins.append(
                BigQueryAgentAnalyticsPlugin(
                    project_id=project_id,
                    dataset_id=dataset_id,
                    location=location,
                    config=BigQueryLoggerConfig(
                        gcs_bucket_name=os.environ.get("BQ_ANALYTICS_GCS_BUCKET"),
                        connection_id=os.environ.get("BQ_ANALYTICS_CONNECTION_ID"),
                    ),
                )
            )
        except Exception as exc:
            _LOGGER.warning(
                "bq_analytics_init_skipped",
                f"Skipped BigQuery Analytics Plugin initialization: {exc}",
            )
    return plugins


root_agent = build_root_agent()

# ADK App name MUST match the directory name (`app`)
app = App(
    root_agent=root_agent,
    name="app",
    plugins=_build_app_plugins(),
    events_compaction_config=build_adk_compaction_config(_SETTINGS),
    context_cache_config=build_adk_context_cache_config(_SETTINGS),
    resumability_config=ResumabilityConfig(is_resumable=True),
)
