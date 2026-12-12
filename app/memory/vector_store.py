"""Persistent vector store for enterprise expense policy retrieval + Vertex AI Search hook.

Combines:
1. A persistent SQLite-backed TF-IDF / cosine-similarity vector store indexing
   corporate policy clauses (works offline, zero API dependencies, persisted
   across process restarts).
2. A Vertex AI Search (``VertexAiSearchTool``) factory for managed enterprise
   datastore retrieval when ``VERTEX_AI_SEARCH_DATASTORE_ID`` is set.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import AppSettings, get_settings


@dataclass(frozen=True)
class PolicyDocument:
    """Single policy clause stored in the vector index."""

    clause_id: str
    title: str
    category: str
    content: str
    effective_date: str = "2026-01-01"


DEFAULT_POLICY_CORPUS: tuple[PolicyDocument, ...] = (
    PolicyDocument(
        clause_id="POL-FIN-001",
        title="Human-in-the-Loop Approval Threshold",
        category="governance",
        content=(
            "All expense claims totaling $100.00 USD or more require explicit "
            "human manager approval before reimbursement. Routine compliant "
            "claims strictly under $100.00 with an itemized receipt and preferred "
            "or standard vendor may be auto-approved."
        ),
    ),
    PolicyDocument(
        clause_id="POL-FIN-002",
        title="Itemized Receipt Requirement",
        category="receipts",
        content=(
            "An itemized receipt must be attached for every expense exceeding "
            "$25.00 USD. Claims above $25.00 without an attached receipt cannot "
            "be auto-approved and must be escalated to a human finance reviewer."
        ),
    ),
    PolicyDocument(
        clause_id="POL-FIN-003",
        title="Meals & Per-Diem Caps",
        category="meals",
        content=(
            "Individual meal expenses are capped at $75/day in standard cities "
            "and $110/day in tier-1 metro hubs (New York, San Francisco, London, "
            "Tokyo). Alcohol-only receipts are prohibited without VP pre-approval."
        ),
    ),
    PolicyDocument(
        clause_id="POL-FIN-004",
        title="Lodging & Business Travel Standards",
        category="lodging",
        content=(
            "Standard hotel lodging is capped at $275/night in standard cities "
            "and $375/night in tier-1 metro hubs. Economy or economy-plus airfare "
            "is required for domestic travel under 6 hours; maximum single travel "
            "claim limit is $2,500 without executive pre-authorization."
        ),
    ),
    PolicyDocument(
        clause_id="POL-FIN-005",
        title="Software Subscriptions & Cloud Tooling",
        category="software",
        content=(
            "Developer software subscriptions under $150/month from approved "
            "preferred vendors are permitted for engineering and operations teams. "
            "Annual licenses over $500 require IT Security and manager sign-off."
        ),
    ),
    PolicyDocument(
        clause_id="POL-FIN-006",
        title="Duplicate Claims & Split-Transaction Fraud Prevention",
        category="fraud",
        content=(
            "Submitting duplicate invoices for the same vendor, date window (7 days), "
            "and amount, or intentionally splitting a single purchase into multiple "
            "claims below $100 to evade manager review, constitutes a policy breach "
            "and triggers mandatory fraud escalation."
        ),
    ),
    PolicyDocument(
        clause_id="POL-FIN-007",
        title="Vendor Risk Tiers & Watchlist Screening",
        category="vendors",
        content=(
            "Expenses paid to watchlisted shell vendors, cryptocurrency brokers, "
            "or unverified merchants are flagged high/critical risk and blocked "
            "from automated reimbursement pending forensic finance review."
        ),
    ),
    PolicyDocument(
        clause_id="POL-FIN-008",
        title="Client Entertainment & Gift Limits",
        category="client_entertainment",
        content=(
            "Client entertainment expenses require itemized attendee lists and "
            "a clear business purpose. Claims exceeding $500 require director-level "
            "approval and anti-bribery compliance attestation."
        ),
    ),
)


_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


class PolicyVectorStore:
    """SQLite-persisted TF-IDF vector index for enterprise policy search."""

    def __init__(self, db_path: str = "data/policy_vectors.db") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._ensure_seeded()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS policy_vectors (
                clause_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                content TEXT NOT NULL,
                effective_date TEXT NOT NULL,
                tf_vector_json TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def _ensure_seeded(self) -> None:
        cur = self._conn.execute("SELECT COUNT(*) FROM policy_vectors")
        if cur.fetchone()[0] > 0:
            return
        for doc in DEFAULT_POLICY_CORPUS:
            self.upsert_document(doc)

    def upsert_document(self, doc: PolicyDocument) -> None:
        tokens = _tokenize(f"{doc.clause_id} {doc.title} {doc.category} {doc.content}")
        counts = Counter(tokens)
        total = max(1, len(tokens))
        tf_vector = {term: count / total for term, count in counts.items()}
        self._conn.execute(
            """
            INSERT OR REPLACE INTO policy_vectors (
                clause_id, title, category, content, effective_date, tf_vector_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                doc.clause_id,
                doc.title,
                doc.category,
                doc.content,
                doc.effective_date,
                json.dumps(tf_vector),
            ),
        )
        self._conn.commit()

    def search(self, query: str, *, top_k: int = 3) -> list[dict[str, Any]]:
        """Retrieve top-k matching enterprise policy clauses using cosine similarity."""
        query_tokens = _tokenize(query)
        if not query_tokens:
            return []

        rows = self._conn.execute("SELECT * FROM policy_vectors").fetchall()
        if not rows:
            return []

        docs = []
        df: Counter[str] = Counter()
        for row in rows:
            tf = json.loads(row["tf_vector_json"])
            docs.append((dict(row), tf))
            for term in tf:
                df[term] += 1

        n_docs = len(docs)
        idf = {
            term: math.log((1 + n_docs) / (1 + freq)) + 1.0
            for term, freq in df.items()
        }

        q_counts = Counter(query_tokens)
        q_total = len(query_tokens)
        q_vec = {
            term: (cnt / q_total) * idf.get(term, 1.0)
            for term, cnt in q_counts.items()
        }
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0

        scored: list[tuple[float, dict[str, Any]]] = []
        for doc_dict, tf in docs:
            d_vec = {
                term: weight * idf.get(term, 1.0)
                for term, weight in tf.items()
            }
            d_norm = math.sqrt(sum(v * v for v in d_vec.values())) or 1.0
            dot = sum(
                q_val * d_vec.get(term, 0.0) for term, q_val in q_vec.items()
            )
            score = dot / (q_norm * d_norm)
            if score > 0.0:
                scored.append(
                    (
                        score,
                        {
                            "clause_id": doc_dict["clause_id"],
                            "title": doc_dict["title"],
                            "category": doc_dict["category"],
                            "content": doc_dict["content"],
                            "effective_date": doc_dict["effective_date"],
                            "relevance_score": round(score, 4),
                        },
                    )
                )

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:top_k]]

    def close(self) -> None:
        self._conn.close()


_DEFAULT_VECTOR_STORE: PolicyVectorStore | None = None


def get_policy_vector_store(
    db_path: str | None = None,
) -> PolicyVectorStore:
    """Return process-wide persistent SQLite policy vector store."""
    global _DEFAULT_VECTOR_STORE
    if db_path is not None:
        return PolicyVectorStore(db_path=db_path)
    if _DEFAULT_VECTOR_STORE is None:
        _DEFAULT_VECTOR_STORE = PolicyVectorStore()
    return _DEFAULT_VECTOR_STORE


def build_vertex_ai_search_tool(settings: AppSettings | None = None):
    """Build ADK ``VertexAiSearchTool`` if a Vertex AI Search datastore is configured."""
    cfg = settings or get_settings()
    if not cfg.vertex_ai_search_datastore_id:
        return None
    try:
        from google.adk.tools import VertexAiSearchTool  # type: ignore[import-untyped]

        return VertexAiSearchTool(
            data_store_id=cfg.vertex_ai_search_datastore_id
        )
    except ImportError:
        return None
