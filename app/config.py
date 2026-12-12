"""Centralized application configuration for Expense Sentinel Agent.

Uses Pydantic Settings with Google Cloud Secret Manager integration so that
zero credentials, API keys, or environment-specific URLs are ever hardcoded.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.security.secrets import SecretManagerConfigProvider


class AppSettings(BaseSettings):
    """Typed runtime configuration loaded from environment and Secret Manager."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application Identity
    app_name: str = Field(
        default="app",
        description="ADK App directory name (must match the `app/` package directory).",
    )
    service_name: str = Field(
        default="expense-sentinel-agent",
        description="Service identifier used for OpenTelemetry and Cloud Logging.",
    )
    environment: str = Field(
        default="local",
        description="Runtime environment: local, staging, or prod.",
    )
    agent_version: str = Field(
        default="1.0.0",
        description="Semantic version attached to telemetry spans and audit trails.",
    )

    # Google Cloud & Auth
    google_cloud_project: str = Field(
        default="",
        alias="GOOGLE_CLOUD_PROJECT",
        description="Target GCP project ID (never hardcoded in source).",
    )
    google_cloud_location: str = Field(
        default="global",
        alias="GOOGLE_CLOUD_LOCATION",
        description="Vertex AI / Gemini platform location.",
    )
    google_genai_use_enterprise: bool = Field(
        default=True,
        alias="GOOGLE_GENAI_USE_ENTERPRISE",
        description="Use Vertex AI / Gemini Enterprise platform endpoints when True.",
    )
    use_secret_manager: bool = Field(
        default=False,
        alias="USE_SECRET_MANAGER",
        description="When True, fetch secrets directly from GCP Secret Manager.",
    )
    gemini_api_key_secret_id: str = Field(
        default="expense-sentinel-gemini-api-key",
        alias="GEMINI_API_KEY_SECRET_ID",
        description="Secret Manager ID storing the Gemini API key (if AI Studio mode).",
    )
    db_password_secret_id: str = Field(
        default="expense-sentinel-agent-db-password",
        alias="DB_PASSWORD_SECRET_ID",
        description="Secret Manager ID storing the Cloud SQL PostgreSQL password.",
    )

    # Strategic Model Routing Tiers
    # Preserves scaffolded default fast model while exposing Pro tier for planning.
    fast_model: str = Field(
        default="gemini-3.8-flash",
        alias="FAST_MODEL",
        description="Low-latency Flash model for triage, tool calls, compaction, and safety checks.",
    )
    pro_model: str = Field(
        default="gemini-3.8-pro",
        alias="PRO_MODEL",
        description="High-reasoning Pro model for complex risk synthesis, policy planning, and critique.",
    )

    # Business Policy & HITL Governance Knobs
    hitl_approval_threshold_usd: float = Field(
        default=100.0,
        alias="HITL_APPROVAL_THRESHOLD_USD",
        description="Expenses >= this USD threshold strictly require human-in-the-loop approval.",
    )
    pro_escalation_threshold_usd: float = Field(
        default=1000.0,
        alias="PRO_ESCALATION_THRESHOLD_USD",
        description="High-value expenses >= this USD threshold automatically route to Pro reasoning.",
    )

    # Context Compaction & Caching
    compaction_token_threshold: int = Field(
        default=24000,
        alias="COMPACTION_TOKEN_THRESHOLD",
        description="Prompt token threshold triggering ADK history compaction.",
    )
    compaction_event_retention_size: int = Field(
        default=6,
        alias="COMPACTION_EVENT_RETENTION_SIZE",
        description="Number of recent raw conversation events retained uncompacted.",
    )
    context_cache_min_tokens: int = Field(
        default=2048,
        alias="CONTEXT_CACHE_MIN_TOKENS",
        description="Minimum tokens before Vertex AI Context Caching activates.",
    )
    context_cache_ttl_seconds: int = Field(
        default=1800,
        alias="CONTEXT_CACHE_TTL_SECONDS",
        description="TTL in seconds for cached context windows.",
    )

    # Persistent Storage & Memory
    local_db_path: str = Field(
        default=str(Path("data") / "expense_sentinel.db"),
        alias="LOCAL_DB_PATH",
        description="SQLite database path for persistent local sessions, claims, and approvals.",
    )
    vertex_ai_search_datastore_id: str = Field(
        default="",
        alias="VERTEX_AI_SEARCH_DATASTORE_ID",
        description="Optional Vertex AI Search datastore resource ID for enterprise policies.",
    )
    memory_bank_engine_id: str = Field(
        default="",
        alias="MEMORY_BANK_ENGINE_ID",
        description="Optional Agent Engine resource ID for Vertex AI Memory Bank.",
    )

    # Security Guardrails & Privacy
    model_armor_template_id: str = Field(
        default="",
        alias="MODEL_ARMOR_TEMPLATE_ID",
        description="Optional Google Cloud Model Armor template ID for prompt/response screening.",
    )
    model_armor_location: str = Field(
        default="us-central1",
        alias="MODEL_ARMOR_LOCATION",
        description="Regional endpoint for Model Armor (regional, not global).",
    )
    enable_cloud_dlp: bool = Field(
        default=False,
        alias="ENABLE_CLOUD_DLP",
        description="When True, use Google Cloud DLP API for PII de-identification.",
    )

    # Observability
    log_level: str = Field(
        default="INFO",
        alias="LOG_LEVEL",
        description="Structured JSON logging threshold.",
    )
    enable_otel_cloud_trace: bool = Field(
        default=False,
        alias="ENABLE_OTEL_CLOUD_TRACE",
        description="Export OpenTelemetry spans to Google Cloud Trace.",
    )
    bq_analytics_dataset_id: str = Field(
        default="adk_agent_analytics",
        alias="BQ_ANALYTICS_DATASET_ID",
        description="BigQuery dataset ID for ADK BigQuery Agent Analytics Plugin.",
    )

    def resolve_gemini_api_key(
        self, secret_provider: SecretManagerConfigProvider | None = None
    ) -> str | None:
        """Resolve Gemini API key via Secret Manager (never hardcoded)."""
        provider = secret_provider or SecretManagerConfigProvider(
            project_id=self.google_cloud_project,
            environment=self.environment,
        )
        return provider.get_secret(
            self.gemini_api_key_secret_id,
            env_var_fallback="GEMINI_API_KEY",
            required=False,
        ) or os.environ.get("GOOGLE_API_KEY")

    def resolve_db_password(
        self, secret_provider: SecretManagerConfigProvider | None = None
    ) -> str | None:
        """Resolve Cloud SQL password via Secret Manager or Cloud Run secret ref."""
        provider = secret_provider or SecretManagerConfigProvider(
            project_id=self.google_cloud_project,
            environment=self.environment,
        )
        return provider.get_secret(
            self.db_password_secret_id,
            env_var_fallback="DB_PASS",
            required=False,
        )


@lru_cache(maxsize=1)
def get_settings() -> AppSettings:
    """Return cached singleton settings instance."""
    return AppSettings()
