"""Persistent SQLite repository for expense claims, sessions, HITL approvals, and memories.

Provides durable state persistence across restarts for local/edge environments
and complements Cloud SQL PostgreSQL (ADK ``DatabaseSessionService``) in Cloud Run.
All persisted descriptions, audit logs, and memories pass through ``PIIRedactor``
before touching disk.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from app.observability.pii_redactor import PIIRedactor, get_pii_redactor


_SEED_CLAIMS = [
    {
        "claim_id": "EXP-2026-0001",
        "employee_id": "emp-alex-01",
        "department": "engineering",
        "amount_usd": 48.50,
        "currency": "USD",
        "category": "meals",
        "vendor_name": "Harbor Bistro Cafe",
        "expense_date": "2026-11-10",
        "description": "Working team lunch during sprint architecture review",
        "city": "Austin",
        "receipt_attached": 1,
        "status": "auto_approved",
        "risk_level": "low",
        "risk_score": 0.08,
    },
    {
        "claim_id": "EXP-2026-0002",
        "employee_id": "emp-maya-02",
        "department": "sales",
        "amount_usd": 340.00,
        "currency": "USD",
        "category": "lodging",
        "vendor_name": "CloudNine Suites",
        "expense_date": "2026-11-12",
        "description": "Two-night hotel stay for synthetic customer summit",
        "city": "Chicago",
        "receipt_attached": 1,
        "status": "approved_by_human",
        "risk_level": "medium",
        "risk_score": 0.35,
    },
    {
        "claim_id": "EXP-2026-0003",
        "employee_id": "emp-jordan-03",
        "department": "operations",
        "amount_usd": 79.99,
        "currency": "USD",
        "category": "software",
        "vendor_name": "DevFlow Analytics",
        "expense_date": "2026-11-14",
        "description": "Monthly observability CLI seat renewal",
        "city": "Seattle",
        "receipt_attached": 1,
        "status": "auto_approved",
        "risk_level": "low",
        "risk_score": 0.05,
    },
]


class PersistentExpenseRepository:
    """Thread-safe SQLite store backing claims, sessions, HITL queue, and memories."""

    def __init__(
        self,
        db_path: str = "data/expense_sentinel.db",
        *,
        seed_demo_data: bool = True,
        redactor: PIIRedactor | None = None,
    ) -> None:
        self.db_path = db_path
        self.redactor = redactor or get_pii_redactor()
        self._lock = threading.RLock()
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        if seed_demo_data:
            self._seed_if_empty()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS expense_claims (
                    claim_id TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    department TEXT NOT NULL,
                    amount_usd REAL NOT NULL,
                    currency TEXT NOT NULL,
                    category TEXT NOT NULL,
                    vendor_name TEXT NOT NULL,
                    expense_date TEXT NOT NULL,
                    description TEXT NOT NULL,
                    city TEXT NOT NULL,
                    receipt_attached INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    risk_level TEXT NOT NULL,
                    risk_score REAL NOT NULL,
                    trace_id TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS approval_requests (
                    approval_id TEXT PRIMARY KEY,
                    claim_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    trace_id TEXT NOT NULL,
                    employee_id TEXT NOT NULL,
                    amount_usd REAL NOT NULL,
                    category TEXT NOT NULL,
                    vendor_name TEXT NOT NULL,
                    risk_level TEXT NOT NULL,
                    risk_summary TEXT NOT NULL,
                    policy_citations_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reviewer_id TEXT DEFAULT '',
                    reviewer_notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    decided_at TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS session_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session_summaries (
                    session_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    compacted_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS long_term_memories (
                    memory_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    fact TEXT NOT NULL,
                    source_session_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action_id TEXT NOT NULL,
                    trace_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    action_name TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def _seed_if_empty(self) -> None:
        with self._lock:
            cur = self._conn.execute("SELECT COUNT(*) FROM expense_claims")
            if cur.fetchone()[0] > 0:
                return
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            for item in _SEED_CLAIMS:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO expense_claims (
                        claim_id, employee_id, department, amount_usd, currency,
                        category, vendor_name, expense_date, description, city,
                        receipt_attached, status, risk_level, risk_score,
                        trace_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                    """,
                    (
                        item["claim_id"],
                        item["employee_id"],
                        item["department"],
                        item["amount_usd"],
                        item["currency"],
                        item["category"],
                        item["vendor_name"],
                        item["expense_date"],
                        item["description"],
                        item["city"],
                        item["receipt_attached"],
                        item["status"],
                        item["risk_level"],
                        item["risk_score"],
                        now,
                        now,
                    ),
                )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Expense Claims
    # ------------------------------------------------------------------

    def upsert_claim(self, claim: dict[str, Any]) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        safe_desc = self.redactor.redact_text(str(claim.get("description", "")))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO expense_claims (
                    claim_id, employee_id, department, amount_usd, currency,
                    category, vendor_name, expense_date, description, city,
                    receipt_attached, status, risk_level, risk_score,
                    trace_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(claim_id) DO UPDATE SET
                    status=excluded.status,
                    risk_level=excluded.risk_level,
                    risk_score=excluded.risk_score,
                    trace_id=excluded.trace_id,
                    updated_at=excluded.updated_at
                """,
                (
                    claim["claim_id"],
                    claim["employee_id"],
                    claim.get("department", "engineering"),
                    float(claim["amount_usd"]),
                    claim.get("currency", "USD"),
                    str(claim["category"]),
                    claim["vendor_name"],
                    claim["expense_date"],
                    safe_desc,
                    claim.get("city", "Austin"),
                    1 if claim.get("receipt_attached", True) else 0,
                    str(claim.get("status", "pending_human_approval")),
                    str(claim.get("risk_level", "low")),
                    float(claim.get("risk_score", 0.0)),
                    str(claim.get("trace_id", "")),
                    now,
                    now,
                ),
            )
            self._conn.commit()

    def get_claim(self, claim_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM expense_claims WHERE claim_id = ?", (claim_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_claims(
        self,
        *,
        employee_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if employee_id:
                rows = self._conn.execute(
                    """
                    SELECT * FROM expense_claims
                    WHERE employee_id = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (employee_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM expense_claims
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def find_potential_duplicates(
        self,
        *,
        claim_id: str,
        employee_id: str,
        vendor_name: str,
        amount_usd: float,
        expense_date: str,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM expense_claims
                WHERE claim_id != ?
                  AND employee_id = ?
                  AND LOWER(vendor_name) = LOWER(?)
                  AND ABS(amount_usd - ?) <= 0.05
                """,
                (claim_id, employee_id, vendor_name, float(amount_usd)),
            ).fetchall()
            matches: list[dict[str, Any]] = []
            try:
                target_dt = dt.date.fromisoformat(expense_date)
            except ValueError:
                target_dt = None
            for row in rows:
                item = dict(row)
                if target_dt is not None:
                    try:
                        other_dt = dt.date.fromisoformat(item["expense_date"])
                        if abs((target_dt - other_dt).days) <= 7:
                            matches.append(item)
                    except ValueError:
                        matches.append(item)
                else:
                    matches.append(item)
            return matches

    # ------------------------------------------------------------------
    # HITL Approval Requests
    # ------------------------------------------------------------------

    def create_approval_request(self, req: dict[str, Any]) -> dict[str, Any]:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        safe_summary = self.redactor.redact_text(str(req["risk_summary"]))
        record = {
            "approval_id": req["approval_id"],
            "claim_id": req["claim_id"],
            "session_id": req["session_id"],
            "trace_id": req.get("trace_id", ""),
            "employee_id": req["employee_id"],
            "amount_usd": float(req["amount_usd"]),
            "category": str(req["category"]),
            "vendor_name": req["vendor_name"],
            "risk_level": str(req["risk_level"]),
            "risk_summary": safe_summary,
            "policy_citations": req.get("policy_citations", []),
            "status": "pending_human_approval",
            "reviewer_id": "",
            "reviewer_notes": "",
            "created_at": now,
            "decided_at": "",
        }
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO approval_requests (
                    approval_id, claim_id, session_id, trace_id, employee_id,
                    amount_usd, category, vendor_name, risk_level, risk_summary,
                    policy_citations_json, status, reviewer_id, reviewer_notes,
                    created_at, decided_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, '')
                """,
                (
                    record["approval_id"],
                    record["claim_id"],
                    record["session_id"],
                    record["trace_id"],
                    record["employee_id"],
                    record["amount_usd"],
                    record["category"],
                    record["vendor_name"],
                    record["risk_level"],
                    record["risk_summary"],
                    json.dumps(record["policy_citations"]),
                    record["status"],
                    now,
                ),
            )
            self._conn.commit()
        return record

    def _hydrate_approval(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["policy_citations"] = json.loads(
            item.pop("policy_citations_json", "[]")
        )
        return item

    def get_approval_request(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM approval_requests WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
            return self._hydrate_approval(row) if row else None

    def list_approval_requests(
        self, *, status: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    """
                    SELECT * FROM approval_requests
                    WHERE status = ?
                    ORDER BY created_at DESC
                    """,
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM approval_requests ORDER BY created_at DESC"
                ).fetchall()
            return [self._hydrate_approval(r) for r in rows]

    def resolve_approval_request(
        self,
        *,
        approval_id: str,
        final_status: str,
        reviewer_id: str,
        reviewer_notes: str,
    ) -> dict[str, Any] | None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        safe_notes = self.redactor.redact_text(reviewer_notes)
        with self._lock:
            existing = self.get_approval_request(approval_id)
            if existing is None:
                return None
            self._conn.execute(
                """
                UPDATE approval_requests
                SET status = ?, reviewer_id = ?, reviewer_notes = ?, decided_at = ?
                WHERE approval_id = ?
                """,
                (final_status, reviewer_id, safe_notes, now, approval_id),
            )
            self._conn.execute(
                """
                UPDATE expense_claims
                SET status = ?, updated_at = ?
                WHERE claim_id = ?
                """,
                (final_status, now, existing["claim_id"]),
            )
            self._conn.commit()
            return self.get_approval_request(approval_id)

    # ------------------------------------------------------------------
    # Persistent Session History & Compaction Checkpoints
    # ------------------------------------------------------------------

    def append_session_message(
        self,
        *,
        session_id: str,
        user_id: str,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        safe_content = self.redactor.redact_text(content)
        safe_meta = self.redactor.redact_payload(metadata or {})
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO session_messages (
                    session_id, user_id, role, content, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    user_id,
                    role,
                    safe_content,
                    json.dumps(safe_meta),
                    now,
                ),
            )
            self._conn.commit()

    def get_session_messages(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT role, content, metadata_json, created_at
                FROM session_messages
                WHERE session_id = ?
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
            return [
                {
                    "role": r["role"],
                    "content": r["content"],
                    "metadata": json.loads(r["metadata_json"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def save_session_summary(
        self,
        *,
        session_id: str,
        user_id: str,
        summary: str,
        compacted_count: int,
    ) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        safe_summary = self.redactor.redact_text(summary)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO session_summaries (
                    session_id, user_id, summary, compacted_count, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    summary=excluded.summary,
                    compacted_count=excluded.compacted_count,
                    updated_at=excluded.updated_at
                """,
                (session_id, user_id, safe_summary, compacted_count, now),
            )
            self._conn.commit()

    def get_session_summary(self, session_id: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT summary FROM session_summaries WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return str(row["summary"]) if row else ""

    # ------------------------------------------------------------------
    # Long-Term Consolidated Memories (PII-scrubbed)
    # ------------------------------------------------------------------

    def save_memory(
        self,
        *,
        memory_id: str,
        user_id: str,
        topic: str,
        fact: str,
        source_session_id: str,
    ) -> dict[str, Any]:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        safe_fact = self.redactor.redact_text(fact)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO long_term_memories (
                    memory_id, user_id, topic, fact, source_session_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (memory_id, user_id, topic, safe_fact, source_session_id, now),
            )
            self._conn.commit()
        return {
            "memory_id": memory_id,
            "user_id": user_id,
            "topic": topic,
            "fact": safe_fact,
            "source_session_id": source_session_id,
            "created_at": now,
        }

    def list_memories(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM long_term_memories
                WHERE user_id = ?
                ORDER BY created_at DESC
                """,
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_audit_event(self, record: dict[str, Any]) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        safe_payload = self.redactor.redact_payload(record)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO audit_events (
                    action_id, trace_id, session_id, actor, action_type,
                    action_name, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(safe_payload.get("action_id", "")),
                    str(safe_payload.get("trace_id", "")),
                    str(safe_payload.get("session_id", "")),
                    str(safe_payload.get("actor", "")),
                    str(safe_payload.get("action_type", "")),
                    str(safe_payload.get("action_name", "")),
                    json.dumps(safe_payload),
                    now,
                ),
            )
            self._conn.commit()

    def list_audit_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT payload_json FROM audit_events
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_DEFAULT_REPO: PersistentExpenseRepository | None = None


def get_expense_repository(
    db_path: str | None = None,
) -> PersistentExpenseRepository:
    """Return process-wide persistent SQLite expense repository."""
    global _DEFAULT_REPO
    if db_path is not None:
        return PersistentExpenseRepository(db_path=db_path)
    if _DEFAULT_REPO is None:
        from app.config import get_settings

        _DEFAULT_REPO = PersistentExpenseRepository(
            db_path=get_settings().local_db_path
        )
    return _DEFAULT_REPO


def set_expense_repository(repo: PersistentExpenseRepository | None) -> None:
    """Override the process-wide repository (for isolated testing)."""
    global _DEFAULT_REPO
    _DEFAULT_REPO = repo
