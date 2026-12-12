"""Process-wide ADK session, artifact, and memory services shared by every surface.

Supports three persistence tiers automatically based on environment:
1. **Cloud SQL PostgreSQL** (`INSTANCE_CONNECTION_NAME` + Secret Manager `DB_PASS`)
   via ADK ``DatabaseSessionService`` in Cloud Run production.
2. **Vertex AI Agent Engine Sessions & Memory Bank** (`MEMORY_BANK_ENGINE_ID`)
   for managed cross-session state and Memory Bank extraction.
3. **Local Persistent SQLite** (`sqlite+aiosqlite:///./data/adk_sessions.db`)
   for durable local development across restarts (or ``InMemorySessionService``
   when ``USE_IN_MEMORY_SESSION=true`` for ephemeral unit tests).
"""

from __future__ import annotations

import functools
import os
from pathlib import Path

from app.config import get_settings

SESSION_SERVICE_URI = "shared://session"
ARTIFACT_SERVICE_URI = "shared://artifact"

_AGENT_DIR = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)


def resolve_session_service_uri() -> str:
    """Determine the persistent ADK session service URI from runtime config."""
    from urllib.parse import quote

    settings = get_settings()

    if os.environ.get("USE_IN_MEMORY_SESSION", "false").lower() == "true":
        return "memory://"

    if settings.memory_bank_engine_id:
        return f"agentengine://{settings.memory_bank_engine_id}"

    db_user = os.environ.get("DB_USER", "postgres")
    db_name = os.environ.get("DB_NAME", "postgres")
    db_pass = settings.resolve_db_password()
    instance_connection_name = os.environ.get("INSTANCE_CONNECTION_NAME")

    if instance_connection_name and db_pass:
        encoded_user = quote(db_user, safe="")
        encoded_pass = quote(db_pass, safe="")
        encoded_instance = instance_connection_name.replace(":", "%3A")
        return (
            f"postgresql+asyncpg://{encoded_user}:{encoded_pass}@"
            f"/{db_name}?host=/cloudsql/{encoded_instance}"
        )

    sqlite_path = Path("data") / "adk_sessions.db"
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite+aiosqlite:///{sqlite_path.resolve()}"


@functools.cache
def get_session_service():
    """Return process-wide persistent ADK session service."""
    from google.adk.cli.utils.service_factory import (  # type: ignore[import-untyped]
        create_session_service_from_options,
    )
    from google.adk.sessions.in_memory_session_service import (  # type: ignore[import-untyped]
        InMemorySessionService,
    )

    uri = resolve_session_service_uri()
    if uri == "memory://":
        return InMemorySessionService()

    try:
        return create_session_service_from_options(
            base_dir=_AGENT_DIR,
            session_service_uri=uri,
        )
    except Exception:
        return InMemorySessionService()


@functools.cache
def get_artifact_service():
    """Return process-wide artifact service: GCS when bucket is set, else in-memory."""
    from google.adk.artifacts import (  # type: ignore[import-untyped]
        GcsArtifactService,
        InMemoryArtifactService,
    )

    if bucket := os.environ.get("LOGS_BUCKET_NAME"):
        return GcsArtifactService(bucket_name=bucket)
    return InMemoryArtifactService()


@functools.cache
def get_memory_service():
    """Return process-wide Memory Bank service (Vertex AI Memory Bank or local fallback)."""
    from google.adk.memory import InMemoryMemoryService  # type: ignore[import-untyped]

    settings = get_settings()
    if settings.memory_bank_engine_id and settings.google_cloud_project:
        try:
            from google.adk.memory import VertexAiMemoryBankService  # type: ignore[import-untyped]

            return VertexAiMemoryBankService(
                project=settings.google_cloud_project,
                location=settings.model_armor_location,
                agent_engine_id=settings.memory_bank_engine_id,
            )
        except Exception:
            pass
    return InMemoryMemoryService()


def register_shared_services() -> None:
    """Register ``shared://`` URIs with the ADK service registry when ADK is installed."""
    try:
        from google.adk.cli.service_registry import get_service_registry  # type: ignore[import-untyped]

        registry = get_service_registry()
        registry.register_session_service(
            "shared", lambda uri, **kw: get_session_service()
        )
        registry.register_artifact_service(
            "shared", lambda uri, **kw: get_artifact_service()
        )
    except ImportError:
        pass


register_shared_services()
