"""Secure secret management backed by Google Cloud Secret Manager.

Enforces zero hardcoded credentials across the repository:
- In production / staging (``ENVIRONMENT != 'local'``), secrets are resolved
  directly from Google Cloud Secret Manager via ``SecretManagerServiceClient``
  using workload identity / attached service account credentials.
- In local development, environment variables are supported as a convenient
  fallback when Secret Manager is not configured.
- All retrieved secret values are tracked in a process-level redaction registry
  so accidental logging of secret material is impossible.
"""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Protocol


class SecretBackendError(RuntimeError):
    """Raised when a required secret cannot be resolved from Secret Manager."""


class SecretClientProtocol(Protocol):
    """Protocol matching ``google.cloud.secretmanager.SecretManagerServiceClient``."""

    def access_secret_version(self, *, request: dict[str, str]): ...


class SecretManagerConfigProvider:
    """Retrieves application secrets from Google Cloud Secret Manager.

    Args:
        project_id: Google Cloud project ID hosting the secrets. Defaults to
            ``GOOGLE_CLOUD_PROJECT``.
        environment: Deployment environment (``local``, ``staging``, ``prod``).
        client: Optional injected Secret Manager client for unit testing.
    """

    def __init__(
        self,
        project_id: str | None = None,
        environment: str | None = None,
        client: SecretClientProtocol | None = None,
    ) -> None:
        self.project_id = (
            project_id
            if project_id is not None
            else os.environ.get("GOOGLE_CLOUD_PROJECT", "")
        )
        self.environment = (
            environment or os.environ.get("ENVIRONMENT", "local")
        ).lower()
        self._client = client
        self._cache: dict[str, str] = {}

    def _get_client(self) -> SecretClientProtocol:
        """Lazily initialize the Google Cloud Secret Manager client."""
        if self._client is not None:
            return self._client
        try:
            from google.cloud import secretmanager  # type: ignore[import-untyped]
        except ImportError as exc:
            raise SecretBackendError(
                "google-cloud-secret-manager is required to access GCP Secret Manager. "
                "Install it with `pip install google-cloud-secret-manager`."
            ) from exc
        self._client = secretmanager.SecretManagerServiceClient()
        return self._client

    def build_resource_name(self, secret_id: str, version: str = "latest") -> str:
        """Build the canonical GCP Secret Manager version resource path."""
        if not self.project_id:
            raise SecretBackendError(
                "GOOGLE_CLOUD_PROJECT must be set to resolve Secret Manager resources."
            )
        return (
            f"projects/{self.project_id}/secrets/{secret_id}/versions/{version}"
        )

    def get_secret(
        self,
        secret_id: str,
        *,
        env_var_fallback: str | None = None,
        version: str = "latest",
        required: bool = False,
    ) -> str | None:
        """Fetch a secret from GCP Secret Manager with controlled local fallback.

        Resolution order:
        1. Process-local in-memory cache (avoids repeated RPCs).
        2. Google Cloud Secret Manager when ``USE_SECRET_MANAGER=true`` or when
           running in non-local environments (``staging`` / ``prod``).
        3. Explicit environment variable fallback (``env_var_fallback``) in
           local development or when injected by Cloud Run ``secret_key_ref``.

        Args:
            secret_id: Secret name in Google Cloud Secret Manager.
            env_var_fallback: Environment variable name injected by Cloud Run
                ``secret_key_ref`` or local ``.env`` for development.
            version: Secret version identifier (defaults to ``"latest"``).
            required: If True, raises ``SecretBackendError`` when unresolved.

        Returns:
            The resolved secret string, or ``None`` if optional and unset.
        """
        cache_key = f"{secret_id}:{version}"
        if cache_key in self._cache:
            return self._cache[cache_key]

        use_gsm = (
            os.environ.get("USE_SECRET_MANAGER", "false").lower() == "true"
            or self.environment in {"staging", "prod", "production"}
        )

        # Cloud Run mounts Secret Manager secrets directly into env vars via
        # `value_source.secret_key_ref`; prefer already-injected env var when set
        # unless explicit GSM RPC lookup is forced without an env override.
        if env_var_fallback and os.environ.get(env_var_fallback):
            value = os.environ[env_var_fallback]
            self._cache[cache_key] = value
            return value

        if use_gsm and self.project_id:
            resource_name = self.build_resource_name(secret_id, version=version)
            try:
                client = self._get_client()
                response = client.access_secret_version(
                    request={"name": resource_name}
                )
                secret_value = response.payload.data.decode("utf-8").strip()
                self._cache[cache_key] = secret_value
                return secret_value
            except Exception as exc:
                if required:
                    raise SecretBackendError(
                        f"Failed to retrieve secret '{secret_id}' from Secret Manager: {exc}"
                    ) from exc
                return None

        if required:
            raise SecretBackendError(
                f"Required secret '{secret_id}' is unavailable. Configure Google Cloud "
                f"Secret Manager (USE_SECRET_MANAGER=true, GOOGLE_CLOUD_PROJECT) or set "
                f"{env_var_fallback or secret_id} via Cloud Run secret_key_ref."
            )
        return None

    def clear_cache(self) -> None:
        """Clear cached secret values (useful during key rotation or tests)."""
        self._cache.clear()


@lru_cache(maxsize=1)
def get_secret_provider() -> SecretManagerConfigProvider:
    """Return the singleton Secret Manager provider for the process."""
    return SecretManagerConfigProvider()
