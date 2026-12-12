"""Expense Sentinel Agent package.

Loads ``.env`` if present while keeping ADK imports lazy so pure Python tools,
schemas, observability, guardrails, and tests can run in minimal environments.
"""

from __future__ import annotations

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def __getattr__(name: str):
    if name in {"app", "root_agent"}:
        from app import agent

        return getattr(agent, name)
    raise AttributeError(f"module 'app' has no attribute {name!r}")
