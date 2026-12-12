"""Strategic Model Routing between Flash (fast) and Pro (deep reasoning) tiers.

Routes every agent and dynamic task to the most cost- and latency-appropriate
Gemini model tier:
- **Flash tier** (`FAST_MODEL`): intake triage, deterministic tool-calling
  auditors, event compaction summarization, safety classification, settlement.
- **Pro tier** (`PRO_MODEL`): multi-factor risk synthesis, high-value (>=$1,000)
  or multi-flag policy exception planning, self-evaluation critique.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.config import AppSettings, get_settings


class TaskTier(StrEnum):
    """Canonical reasoning complexity tiers."""

    FAST_FLASH = "flash"
    DEEP_PRO = "pro"


class AgentTaskType(StrEnum):
    """Named workload types routed across the multi-agent architecture."""

    TRIAGE_COORDINATOR = "triage_coordinator"
    POLICY_TOOL_AUDIT = "policy_tool_audit"
    FRAUD_TOOL_AUDIT = "fraud_tool_audit"
    COMPACTION_SUMMARY = "compaction_summary"
    SAFETY_CLASSIFICATION = "safety_classification"
    SETTLEMENT_EXECUTION = "settlement_execution"
    RISK_SYNTHESIS_PLANNING = "risk_synthesis_planning"
    SELF_EVAL_CRITIQUE = "self_eval_critique"
    COMPLEX_EXCEPTION_ANALYSIS = "complex_exception_analysis"


@dataclass(frozen=True)
class ModelRoutingDecision:
    """Auditable record explaining why a specific Gemini model was selected."""

    task_type: str
    tier: TaskTier
    model_name: str
    reason: str
    temperature: float


_PRO_DEFAULT_TASKS = {
    AgentTaskType.RISK_SYNTHESIS_PLANNING,
    AgentTaskType.SELF_EVAL_CRITIQUE,
    AgentTaskType.COMPLEX_EXCEPTION_ANALYSIS,
}


class StrategicModelRouter:
    """Deterministic model router enforcing Flash vs. Pro strategic allocation."""

    def __init__(self, settings: AppSettings | None = None) -> None:
        self._settings = settings or get_settings()

    @property
    def fast_model(self) -> str:
        return self._settings.fast_model

    @property
    def pro_model(self) -> str:
        return self._settings.pro_model

    def select_model(
        self,
        task_type: AgentTaskType,
        *,
        amount_usd: float = 0.0,
        risk_flag_count: int = 0,
        policy_violation_count: int = 0,
    ) -> ModelRoutingDecision:
        """Select optimal Gemini model based on task class and runtime risk signals.

        Args:
            task_type: Workload category being executed.
            amount_usd: Claim dollar amount (triggers Pro escalation above threshold).
            risk_flag_count: Number of fraud/vendor anomalies detected.
            policy_violation_count: Number of hard policy violations detected.

        Returns:
            ``ModelRoutingDecision`` containing selected model, tier, reason,
            and recommended deterministic temperature.
        """
        if task_type in _PRO_DEFAULT_TASKS:
            return ModelRoutingDecision(
                task_type=task_type.value,
                tier=TaskTier.DEEP_PRO,
                model_name=self.pro_model,
                reason=(
                    f"Task '{task_type.value}' requires deep multi-factor reasoning "
                    "and structured planning -> routed to Pro tier."
                ),
                temperature=0.1,
            )

        # Dynamic runtime escalation from Flash -> Pro for complex/high-stakes claims
        if amount_usd >= self._settings.pro_escalation_threshold_usd:
            return ModelRoutingDecision(
                task_type=task_type.value,
                tier=TaskTier.DEEP_PRO,
                model_name=self.pro_model,
                reason=(
                    f"High-value claim (${amount_usd:.2f} >= "
                    f"${self._settings.pro_escalation_threshold_usd:.2f}) escalated "
                    "from Flash to Pro tier for heightened scrutiny."
                ),
                temperature=0.0,
            )

        if risk_flag_count >= 2 or policy_violation_count >= 2:
            return ModelRoutingDecision(
                task_type=task_type.value,
                tier=TaskTier.DEEP_PRO,
                model_name=self.pro_model,
                reason=(
                    f"Compound risk signals (risk_flags={risk_flag_count}, "
                    f"policy_violations={policy_violation_count}) escalated to Pro tier."
                ),
                temperature=0.0,
            )

        return ModelRoutingDecision(
            task_type=task_type.value,
            tier=TaskTier.FAST_FLASH,
            model_name=self.fast_model,
            reason=(
                f"Low-latency structured task '{task_type.value}' within routine "
                "parameters -> routed to Flash tier for speed and cost efficiency."
            ),
            temperature=0.0,
        )


def build_adk_model(decision: ModelRoutingDecision):
    """Wrap a routing decision into an ADK ``Gemini`` model with retry options."""
    from google.adk.models import Gemini  # type: ignore[import-untyped]
    from google.genai import types

    return Gemini(
        model=decision.model_name,
        retry_options=types.HttpRetryOptions(
            attempts=4,
            initial_delay=1.0,
            exp_base=2.0,
            http_status_codes=[429, 500, 503, 504],
        ),
    )
