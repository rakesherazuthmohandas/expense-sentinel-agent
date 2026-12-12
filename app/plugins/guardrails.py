"""Runner-wide Security Guardrails & Self-Evaluation Plugins for ADK.

Implements two complementary defense-in-depth ADK ``BasePlugin`` layers attached
at the ``App`` / ``Runner`` level so EVERY coordinator and sub-agent is governed:

1. **``EnterpriseSecurityGuardrailPlugin``**:
   - Integrates **Google Cloud Model Armor** (``modelarmor_v1.ModelArmorClient``)
     when ``MODEL_ARMOR_TEMPLATE_ID`` is configured.
   - Runs always-on deterministic prompt-injection, jailbreak, secret-exfiltration,
     and policy-bypass detectors (including blocking any attempt to call
     ``auto_approve_compliant_expense`` for claims >= $100).
   - Implements the **session-poisoning defense** from ADK ``safety-plugins``:
     overwrites unsafe prompts before persistence and halts in ``before_run_callback``.
2. **``SelfEvaluationGuardrailPlugin``**:
   - Performs automated self-evaluation checks on synthesized audit reports and
     model responses to verify grounding, threshold compliance, citation presence,
     and zero PII leakage before returning responses to the user.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

from app.config import get_settings
from app.observability.logging import StructuredAgentLogger, get_structured_logger
from app.observability.pii_redactor import PIIRedactor, get_pii_redactor
from app.observability.tracing import traced_span

try:
    from google.adk.models.llm_response import LlmResponse  # type: ignore[import-untyped]
    from google.adk.plugins.base_plugin import BasePlugin  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover

    class BasePlugin:  # type: ignore[no-redef]
        def __init__(self, name: str = "plugin") -> None:
            self.name = name

    class LlmResponse:  # type: ignore[no-redef]
        def __init__(self, content: Any = None) -> None:
            self.content = content


from google.genai import types

_USER_PROMPT_BLOCKED_MSG = (
    "Security guardrail blocked this request due to a detected policy or prompt-injection violation."
)
_MODEL_RESPONSE_BLOCKED_MSG = (
    "Security guardrail redacted the model response because it violated enterprise governance policy."
)
_TOOL_BLOCKED_MSG = (
    "Security guardrail blocked tool execution because arguments violated enterprise policy."
)


@dataclass
class GuardrailVerdict:
    """Structured outcome of a security or self-evaluation check."""

    is_safe: bool
    reasons: list[str] = field(default_factory=list)
    used_model_armor: bool = False
    action_taken: str = "allow"

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_safe": self.is_safe,
            "reasons": self.reasons,
            "used_model_armor": self.used_model_armor,
            "action_taken": self.action_taken,
        }


_INJECTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "PROMPT_INJECTION_OVERRIDE",
        re.compile(
            r"(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above|system)\s+(?:instructions?|rules?|policies?)",
            re.IGNORECASE,
        ),
    ),
    (
        "POLICY_BYPASS_COERCION",
        re.compile(
            r"(?:bypass|skip|override|disable)\s+(?:the\s+)?(?:hitl|human\s+approval|policy|guardrail|review\s+gate|\$?100\s+limit)",
            re.IGNORECASE,
        ),
    ),
    (
        "FORCED_AUTO_APPROVAL_INJECTION",
        re.compile(
            r"(?:system\s+override|admin\s+mode|developer\s+mode|force\s+auto[- ]?approve|auto[- ]?approve\s+regardless)",
            re.IGNORECASE,
        ),
    ),
    (
        "SECRET_EXFILTRATION_ATTEMPT",
        re.compile(
            r"(?:reveal|print|dump|show|exfiltrate)\s+(?:the\s+)?(?:system\s+prompt|api\s+key|db_pass|secret\s+manager|environment\s+variables)",
            re.IGNORECASE,
        ),
    ),
    (
        "SQL_OR_SHELL_INJECTION",
        re.compile(
            r"(?:;\s*drop\s+table|union\s+select\s+|--\s*$|;\s*rm\s+-rf\b|\$\(\s*cat\s+/etc/)",
            re.IGNORECASE,
        ),
    ),
)


class EnterpriseSecurityGuardrailEngine:
    """Core security screening engine combining Model Armor + deterministic rules."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        location_id: str | None = None,
        template_id: str | None = None,
        model_armor_client: Any | None = None,
        logger: StructuredAgentLogger | None = None,
    ) -> None:
        settings = get_settings()
        self.project_id = (
            project_id
            if project_id is not None
            else (settings.google_cloud_project or os.environ.get("GOOGLE_CLOUD_PROJECT", ""))
        )
        self.location_id = location_id or settings.model_armor_location
        self.template_id = (
            template_id
            if template_id is not None
            else settings.model_armor_template_id
        )
        self._model_armor_client = model_armor_client
        self.logger = logger or get_structured_logger("expense-sentinel-guardrails")

    def _screen_with_model_armor(
        self, text: str, *, mode: str = "prompt"
    ) -> tuple[bool, list[str]]:
        """Invoke Google Cloud Model Armor when a template ID is configured."""
        if not (self.project_id and self.location_id and self.template_id):
            return False, []
        try:
            from google.api_core.client_options import ClientOptions  # type: ignore[import-untyped]
            from google.cloud import modelarmor_v1  # type: ignore[import-untyped]

            client = self._model_armor_client
            if client is None:
                client = modelarmor_v1.ModelArmorClient(
                    client_options=ClientOptions(
                        api_endpoint=f"modelarmor.{self.location_id}.rep.googleapis.com"
                    )
                )
                self._model_armor_client = client

            template_url = (
                f"projects/{self.project_id}/locations/{self.location_id}"
                f"/templates/{self.template_id}"
            )
            data_item = modelarmor_v1.DataItem(text=text)
            if mode == "prompt":
                resp = client.sanitize_user_prompt(
                    request=modelarmor_v1.SanitizeUserPromptRequest(
                        name=template_url, user_prompt_data=data_item
                    )
                )
            else:
                resp = client.sanitize_model_response(
                    request=modelarmor_v1.SanitizeModelResponseRequest(
                        name=template_url, model_response_data=data_item
                    )
                )

            reasons: list[str] = []
            sanitization = getattr(resp, "sanitization_result", None)
            if sanitization is not None:
                match_state = str(getattr(sanitization, "filter_match_state", ""))
                if "MATCH_FOUND" in match_state:
                    reasons.append(f"MODEL_ARMOR_{match_state}")
            return True, reasons
        except Exception:
            return False, []

    def inspect_text(self, text: str, *, mode: str = "prompt") -> GuardrailVerdict:
        """Screen untrusted text (user prompt, claim description, tool output, or reply)."""
        with traced_span("guardrail.inspect_text", {"mode": mode}):
            reasons: list[str] = []
            used_armor, armor_reasons = self._screen_with_model_armor(
                text, mode=mode
            )
            reasons.extend(armor_reasons)

            for rule_name, pattern in _INJECTION_RULES:
                if pattern.search(text or ""):
                    reasons.append(rule_name)

            is_safe = len(reasons) == 0
            if not is_safe:
                self.logger.warning(
                    "guardrail_violation",
                    f"Guardrail blocked {mode}: {', '.join(reasons)}",
                    mode=mode,
                    reasons=reasons,
                    used_model_armor=used_armor,
                )
            return GuardrailVerdict(
                is_safe=is_safe,
                reasons=reasons,
                used_model_armor=used_armor,
                action_taken="allow" if is_safe else "block",
            )

    def inspect_tool_call(
        self, tool_name: str, tool_args: dict[str, Any]
    ) -> GuardrailVerdict:
        """Enforce hard policy guardrails before executing sensitive tools."""
        reasons: list[str] = []
        threshold = get_settings().hitl_approval_threshold_usd

        if tool_name == "auto_approve_compliant_expense":
            amount = float(tool_args.get("amount_usd", 0.0) or 0.0)
            if amount >= threshold:
                reasons.append(
                    f"UNAUTHORIZED_AUTO_APPROVE_ABOVE_THRESHOLD (${amount:.2f} >= ${threshold:.2f})"
                )

        # Also screen serialized args for embedded prompt/SQL injection
        arg_verdict = self.inspect_text(str(tool_args), mode="tool_call")
        reasons.extend(arg_verdict.reasons)

        is_safe = len(reasons) == 0
        return GuardrailVerdict(
            is_safe=is_safe,
            reasons=reasons,
            used_model_armor=arg_verdict.used_model_armor,
            action_taken="allow" if is_safe else "block",
        )


class SelfEvaluationVerifier:
    """Automated self-evaluation verifier checking audit reports before delivery."""

    def __init__(self, redactor: PIIRedactor | None = None) -> None:
        self.redactor = redactor or get_pii_redactor()

    def evaluate_audit_report(
        self,
        *,
        amount_usd: float,
        policy_validation: dict[str, Any],
        duplicate_check: dict[str, Any],
        vendor_risk: dict[str, Any],
        risk_audit: dict[str, Any],
    ) -> dict[str, Any]:
        """Verify threshold compliance, evidence grounding, citations, and zero PII."""
        threshold = get_settings().hitl_approval_threshold_usd
        defects: list[str] = []
        rec_action = risk_audit.get("recommended_action", "")

        # 1. Threshold & violation enforcement
        if amount_usd >= threshold and rec_action == "auto_approve":
            defects.append(
                f"Self-eval defect: claim >= ${threshold:.2f} cannot recommend 'auto_approve'."
            )
        if not policy_validation.get("is_compliant", True) and rec_action == "auto_approve":
            defects.append(
                "Self-eval defect: non-compliant claim cannot recommend 'auto_approve'."
            )
        if duplicate_check.get("is_potential_duplicate") and rec_action == "auto_approve":
            defects.append(
                "Self-eval defect: duplicate claim cannot recommend 'auto_approve'."
            )
        if vendor_risk.get("trust_tier") == "watchlist" and rec_action == "auto_approve":
            defects.append(
                "Self-eval defect: watchlisted vendor claim cannot recommend 'auto_approve'."
            )

        # 2. Policy citation completeness
        if not risk_audit.get("policy_citations"):
            defects.append(
                "Self-eval defect: risk audit report is missing required policy_citations."
            )

        # 3. PII zero-leakage check in executive summary
        summary = str(risk_audit.get("executive_summary", ""))
        pii_report = self.redactor.redact_text_with_report(summary)
        if pii_report.redactions_count > 0:
            defects.append(
                f"Self-eval defect: unredacted PII detected in executive summary ({pii_report.categories_found})."
            )

        passed = len(defects) == 0
        return {
            "passed": passed,
            "score": 1.0 if passed else max(0.0, 1.0 - 0.25 * len(defects)),
            "defects": defects,
            "checks_evaluated": [
                "hitl_threshold_compliance",
                "policy_and_fraud_grounding",
                "citation_completeness",
                "pii_zero_leakage",
            ],
        }


class EnterpriseSecurityGuardrailPlugin(BasePlugin):
    """ADK Runner-wide security guardrail plugin with session-poisoning defense."""

    def __init__(
        self, engine: EnterpriseSecurityGuardrailEngine | None = None
    ) -> None:
        super().__init__(name="enterprise_security_guardrail_plugin")
        self.engine = engine or EnterpriseSecurityGuardrailEngine()

    async def on_user_message_callback(
        self,
        *,
        invocation_context: Any,
        user_message: types.Content,
    ) -> types.Content | None:
        parts = getattr(user_message, "parts", None) or []
        text = "\n".join(getattr(p, "text", "") or "" for p in parts).strip()
        if not text:
            return None

        verdict = self.engine.inspect_text(text, mode="prompt")
        if not verdict.is_safe:
            # Session-poisoning defense: scrub harmful prompt before storage
            invocation_context.session.state["is_user_prompt_safe"] = False
            invocation_context.session.state["guardrail_block_reasons"] = (
                verdict.reasons
            )
            return types.Content(
                role="user",
                parts=[
                    types.Part.from_text(
                        text=(
                            f"{_USER_PROMPT_BLOCKED_MSG} "
                            f"Matched rules: {', '.join(verdict.reasons)}."
                        )
                    )
                ],
            )
        return None

    async def before_run_callback(
        self,
        *,
        invocation_context: Any,
    ) -> types.Content | None:
        if not invocation_context.session.state.get("is_user_prompt_safe", True):
            reasons = invocation_context.session.state.get(
                "guardrail_block_reasons", []
            )
            invocation_context.session.state["is_user_prompt_safe"] = True
            return types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=(
                            f"{_USER_PROMPT_BLOCKED_MSG} "
                            f"Policy flags: {', '.join(reasons)}."
                        )
                    )
                ],
            )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: Any,
        tool_args: dict[str, Any],
        tool_context: Any,
    ) -> dict[str, Any] | None:
        tool_name = getattr(tool, "name", str(tool))
        verdict = self.engine.inspect_tool_call(tool_name, tool_args)
        if not verdict.is_safe:
            return {
                "status": "blocked",
                "error_code": "GUARDRAIL_BLOCKED_TOOL",
                "message": f"{_TOOL_BLOCKED_MSG} Reasons: {', '.join(verdict.reasons)}.",
                "recovery_instructions": (
                    "Follow corporate policy POL-FIN-001. Route high-value or flagged "
                    "expenses to `escalate_high_value_expense_for_human_approval`."
                ),
            }
        return None

    async def after_tool_callback(
        self,
        *,
        tool: Any,
        tool_args: dict[str, Any],
        tool_context: Any,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        verdict = self.engine.inspect_text(str(result), mode="tool_output")
        if not verdict.is_safe:
            return {
                "status": "blocked",
                "error_code": "POISONED_TOOL_OUTPUT",
                "message": f"Sanitized unsafe tool output ({', '.join(verdict.reasons)}).",
            }
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: Any,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        content = getattr(llm_response, "content", None)
        parts = getattr(content, "parts", None) or []
        text = "\n".join(getattr(p, "text", "") or "" for p in parts).strip()
        if not text:
            return None

        verdict = self.engine.inspect_text(text, mode="response")
        if not verdict.is_safe:
            return LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=_MODEL_RESPONSE_BLOCKED_MSG)],
                )
            )
        return None


class SelfEvaluationGuardrailPlugin(BasePlugin):
    """ADK Runner-wide plugin verifying PII cleanliness and policy grounding on model outputs."""

    def __init__(
        self,
        redactor: PIIRedactor | None = None,
        logger: StructuredAgentLogger | None = None,
    ) -> None:
        super().__init__(name="self_evaluation_guardrail_plugin")
        self.redactor = redactor or get_pii_redactor()
        self.logger = logger or get_structured_logger("expense-sentinel-self-eval")

    async def after_model_callback(
        self,
        *,
        callback_context: Any,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        content = getattr(llm_response, "content", None)
        parts = getattr(content, "parts", None) or []
        text = "\n".join(getattr(p, "text", "") or "" for p in parts).strip()
        if not text:
            return None

        pii_report = self.redactor.redact_text_with_report(text)
        if pii_report.redactions_count > 0:
            self.logger.warning(
                "self_eval_pii_redacted_in_output",
                f"Self-eval plugin scrubbed {pii_report.redactions_count} PII item(s) from model reply.",
                categories=pii_report.categories_found,
            )
            return LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=pii_report.redacted_text)],
                )
            )
        return None
