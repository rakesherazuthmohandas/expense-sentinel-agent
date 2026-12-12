"""Active PII redaction pipeline backed by Google Cloud DLP and deterministic rules.

Scrubs personally identifiable information (PII) and credential tokens from ALL
strings and nested payloads BEFORE writing to structured logs, session compaction
summaries, persistent storage, or cross-session Memory Bank.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class RedactionSummary:
    """Audit metadata summarizing what PII categories were scrubbed."""

    redacted_text: str
    redactions_count: int = 0
    categories_found: list[str] = field(default_factory=list)
    used_cloud_dlp: bool = False


_SSN_PATTERN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_EMAIL_PATTERN = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
)
_PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}(?!\d)"
)
_CREDIT_CARD_CANDIDATE = re.compile(
    r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)"
)
_API_KEY_PATTERN = re.compile(
    r"\b(?:AIza[0-9A-Za-z_-]{20,}|sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._-]{16,})\b"
)
_BANK_ACCOUNT_PATTERN = re.compile(
    r"\b(?:IBAN[:\s]?[A-Z]{2}\d{2}[A-Z0-9]{11,30}|ACCT[-:\s]?\d{8,17}|ROUTING[-:\s]?\d{9})\b",
    re.IGNORECASE,
)
_IPV4_PATTERN = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\b"
)


def _passes_luhn(digits: str) -> bool:
    """Validate candidate payment card numbers with the Luhn checksum."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    checksum = 0
    parity = len(digits) % 2
    for idx, ch in enumerate(digits):
        d = int(ch)
        if idx % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        checksum += d
    return checksum % 10 == 0


class PIIRedactor:
    """Two-tier PII redaction engine (Cloud DLP API + deterministic regex/Luhn).

    Args:
        enable_cloud_dlp: When True and ``project_id`` is configured, calls
            Google Cloud Sensitive Data Protection (``dlp_v2.DlpServiceClient``)
            to de-identify content using managed infoType detectors.
        project_id: Google Cloud project ID used for Cloud DLP calls.
        dlp_client: Optional injected DLP client for testing.
    """

    CLOUD_DLP_INFO_TYPES = (
        "EMAIL_ADDRESS",
        "PHONE_NUMBER",
        "US_SOCIAL_SECURITY_NUMBER",
        "CREDIT_CARD_NUMBER",
        "IBAN_CODE",
        "IP_ADDRESS",
        "GCP_API_KEY",
    )

    def __init__(
        self,
        enable_cloud_dlp: bool | None = None,
        project_id: str | None = None,
        dlp_client: Any | None = None,
    ) -> None:
        self.enable_cloud_dlp = (
            enable_cloud_dlp
            if enable_cloud_dlp is not None
            else os.environ.get("ENABLE_CLOUD_DLP", "false").lower() == "true"
        )
        self.project_id = (
            project_id
            if project_id is not None
            else os.environ.get("GOOGLE_CLOUD_PROJECT", "")
        )
        self._dlp_client = dlp_client

    def _deidentify_with_cloud_dlp(self, text: str) -> str | None:
        """Invoke Google Cloud DLP ``deidentify_content`` when enabled."""
        if not self.enable_cloud_dlp or not self.project_id:
            return None
        try:
            client = self._dlp_client
            if client is None:
                from google.cloud import dlp_v2  # type: ignore[import-untyped]

                client = dlp_v2.DlpServiceClient()
                self._dlp_client = client

            parent = f"projects/{self.project_id}/locations/global"
            inspect_config = {
                "info_types": [{"name": t} for t in self.CLOUD_DLP_INFO_TYPES]
            }
            deidentify_config = {
                "info_type_transformations": {
                    "transformations": [
                        {
                            "primitive_transformation": {
                                "replace_with_info_type_config": {}
                            }
                        }
                    ]
                }
            }
            response = client.deidentify_content(
                request={
                    "parent": parent,
                    "deidentify_config": deidentify_config,
                    "inspect_config": inspect_config,
                    "item": {"value": text},
                }
            )
            return str(response.item.value)
        except Exception:
            # Fail safe: always continue to local deterministic redaction.
            return None

    def redact_text_with_report(self, text: str) -> RedactionSummary:
        """Scrub all PII from a text string and return a detailed redaction report."""
        if not text:
            return RedactionSummary(redacted_text=text)

        categories: set[str] = set()
        total_count = 0
        used_dlp = False
        working = text

        dlp_output = self._deidentify_with_cloud_dlp(working)
        if dlp_output is not None:
            used_dlp = True
            if dlp_output != working:
                categories.add("CLOUD_DLP")
                total_count += 1
            working = dlp_output

        # Always run deterministic local scrubbers as defense-in-depth
        def _apply(pattern: re.Pattern[str], token: str, category: str) -> None:
            nonlocal working, total_count
            working, count = pattern.subn(token, working)
            if count:
                total_count += count
                categories.add(category)

        _apply(_API_KEY_PATTERN, "[REDACTED_SECRET]", "SECRET_TOKEN")
        _apply(_SSN_PATTERN, "[REDACTED_SSN]", "US_SSN")
        _apply(_EMAIL_PATTERN, "[REDACTED_EMAIL]", "EMAIL_ADDRESS")
        _apply(_PHONE_PATTERN, "[REDACTED_PHONE]", "PHONE_NUMBER")
        _apply(_BANK_ACCOUNT_PATTERN, "[REDACTED_BANK_ACCOUNT]", "BANK_ACCOUNT")
        _apply(_IPV4_PATTERN, "[REDACTED_IP]", "IP_ADDRESS")

        # Credit card detection with Luhn validation to prevent false positives on IDs
        def _replace_card(match: re.Match[str]) -> str:
            nonlocal total_count
            raw = match.group(0)
            digits = re.sub(r"[^0-9]", "", raw)
            if _passes_luhn(digits):
                total_count += 1
                categories.add("CREDIT_CARD_NUMBER")
                return "[REDACTED_CREDIT_CARD]"
            return raw

        working = _CREDIT_CARD_CANDIDATE.sub(_replace_card, working)

        return RedactionSummary(
            redacted_text=working,
            redactions_count=total_count,
            categories_found=sorted(categories),
            used_cloud_dlp=used_dlp,
        )

    def redact_text(self, text: str) -> str:
        """Scrub all PII from a string and return the sanitized string."""
        return self.redact_text_with_report(text).redacted_text

    def redact_payload(self, payload: Any) -> Any:
        """Recursively scrub PII from strings, dicts, lists, and tuples."""
        if isinstance(payload, str):
            return self.redact_text(payload)
        if isinstance(payload, dict):
            redacted: dict[str, Any] = {}
            for key, value in payload.items():
                key_lower = str(key).lower()
                if any(
                    sensitive in key_lower
                    for sensitive in (
                        "password",
                        "api_key",
                        "secret",
                        "token",
                        "authorization",
                        "ssn",
                        "credit_card",
                    )
                ):
                    redacted[str(key)] = "[REDACTED_SECRET_FIELD]"
                else:
                    redacted[str(key)] = self.redact_payload(value)
            return redacted
        if isinstance(payload, list):
            return [self.redact_payload(item) for item in payload]
        if isinstance(payload, tuple):
            return [self.redact_payload(item) for item in payload]
        return payload


_DEFAULT_REDACTOR = PIIRedactor()


def get_pii_redactor() -> PIIRedactor:
    """Return the process-wide default PII redactor instance."""
    return _DEFAULT_REDACTOR
