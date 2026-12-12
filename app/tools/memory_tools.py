"""Persistent knowledge-base and historical memory retrieval tools."""

from __future__ import annotations

from typing import Any

from app.memory.persistent_store import get_expense_repository
from app.memory.vector_store import get_policy_vector_store
from app.observability.tracing import traced_span
from app.schemas import ToolErrorResponse


def search_policy_knowledge_base(
    query: str,
    top_k: int = 3,
) -> dict[str, Any]:
    """Search the persistent vector store for authoritative corporate expense policies.

    Uses TF-IDF cosine similarity over SQLite-persisted corporate policy clauses
    (``POL-FIN-001`` through ``POL-FIN-008``). In production with Vertex AI Search
    configured, complements managed Discovery Engine retrieval.

    Args:
        query: Natural-language policy question or keywords (e.g.,
            ``"hotel lodging nightly cap San Francisco"``).
        top_k: Maximum number of policy clauses to return (integer 1..8).

    Returns:
        Dict containing ``status="success"`` and ranked policy clauses with exact
        ``clause_id`` citations and cosine relevance scores; or a guided
        ``ToolErrorResponse`` if inputs are invalid.
    """
    with traced_span(
        "tool.search_policy_knowledge_base",
        {"query_length": len(query), "top_k": top_k},
    ):
        cleaned = query.strip()
        if len(cleaned) < 2:
            return ToolErrorResponse(
                error_code="EMPTY_SEARCH_QUERY",
                message="Policy search query must be at least 2 characters long.",
                recovery_instructions=(
                    "Supply specific policy keywords (e.g., 'meals per diem', "
                    "'receipt threshold', 'duplicate claim') and call "
                    "`search_policy_knowledge_base` again."
                ),
                valid_examples=["meals per diem cap", "missing receipt over 25"],
                retryable=True,
            ).model_dump(mode="json")

        if not (1 <= top_k <= 8):
            return ToolErrorResponse(
                error_code="INVALID_TOP_K",
                message=f"`top_k={top_k}` must be between 1 and 8.",
                recovery_instructions="Retry `search_policy_knowledge_base` with `top_k=3`.",
                valid_examples=["top_k=3"],
                retryable=True,
            ).model_dump(mode="json")

        matches = get_policy_vector_store().search(cleaned, top_k=top_k)
        return {
            "status": "success",
            "query": cleaned,
            "match_count": len(matches),
            "clauses": matches,
        }


def retrieve_employee_expense_history(
    employee_id: str,
    limit: int = 10,
) -> dict[str, Any]:
    """Retrieve historical expense claims and consolidated cross-session memories for an employee.

    Reads persistent claims and PII-scrubbed long-term memories from SQLite/Cloud SQL
    to provide context on spend velocity, recurring vendors, and prior policy exceptions.

    Args:
        employee_id: Synthetic employee identifier (e.g., ``"emp-alex-01"``).
        limit: Maximum number of recent claims to return (integer 1..50).

    Returns:
        Dict containing recent claims, aggregate spend statistics, and recalled
        long-term memories; or a guided ``ToolErrorResponse`` if arguments fail validation.
    """
    with traced_span(
        "tool.retrieve_employee_expense_history",
        {"expense.employee_id": employee_id, "limit": limit},
    ):
        cleaned_id = employee_id.strip()
        if len(cleaned_id) < 3:
            return ToolErrorResponse(
                error_code="INVALID_EMPLOYEE_ID",
                message="Employee ID must be at least 3 characters long.",
                recovery_instructions=(
                    "Provide a valid synthetic `employee_id` such as 'emp-alex-01' "
                    "and retry `retrieve_employee_expense_history`."
                ),
                valid_examples=["emp-alex-01", "emp-maya-02"],
                retryable=True,
            ).model_dump(mode="json")

        if not (1 <= limit <= 50):
            return ToolErrorResponse(
                error_code="INVALID_HISTORY_LIMIT",
                message=f"`limit={limit}` must be between 1 and 50.",
                recovery_instructions="Retry with `limit=10`.",
                valid_examples=["limit=10"],
                retryable=True,
            ).model_dump(mode="json")

        repo = get_expense_repository()
        claims = repo.list_claims(employee_id=cleaned_id, limit=limit)
        memories = repo.list_memories(user_id=cleaned_id)
        total_spend = round(sum(float(c["amount_usd"]) for c in claims), 2)

        return {
            "status": "success",
            "employee_id": cleaned_id,
            "claim_count": len(claims),
            "total_historical_spend_usd": total_spend,
            "recent_claims": claims,
            "long_term_memories": memories,
        }
