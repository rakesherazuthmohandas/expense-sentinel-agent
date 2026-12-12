"""Unit tests for Category 2: Context & Memory (compaction, persistent DB/vector store, async memory)."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from app.memory.async_consolidator import (
    AsyncMemoryConsolidator,
    MemoryConsolidationJob,
)
from app.memory.compaction import SlidingWindowTokenCompactor
from app.memory.persistent_store import PersistentExpenseRepository
from app.memory.vector_store import PolicyVectorStore
from app.prompts import COORDINATOR_CONSTITUTION


class TestContextAndMemory(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmpdir.name) / "memory_test.db")
        self.vec_path = str(Path(self._tmpdir.name) / "vectors_test.db")

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_system_constitution_contains_governance_rules(self) -> None:
        self.assertIn("Human-in-the-Loop", COORDINATOR_CONSTITUTION)
        self.assertIn("Prompt Injection Resistance", COORDINATOR_CONSTITUTION)
        self.assertIn("Zero PII Exposure", COORDINATOR_CONSTITUTION)

    def test_sliding_window_history_compaction_reduces_tokens_and_scrubs_pii(self) -> None:
        compactor = SlidingWindowTokenCompactor(
            token_threshold=120,
            retention_window=3,
            overlap_size=1,
        )
        messages = [
            {
                "role": "user",
                "content": (
                    f"Turn {i}: Auditing expense receipt with synthetic email "
                    f"user{i}@example.com and SSN 123-45-6789 for quarterly conference travel "
                    f"and software licensing justification details."
                ),
            }
            for i in range(12)
        ]

        result = compactor.compact(messages)
        self.assertTrue(result.was_compacted)
        self.assertLess(result.tokens_after, result.tokens_before)
        self.assertGreater(result.events_compacted_count, 0)
        self.assertNotIn("123-45-6789", result.summary)
        self.assertNotIn("user0@example.com", result.summary)
        self.assertIn("[REDACTED_SSN]", result.summary)

    def test_persistent_session_and_claim_state_survives_restart(self) -> None:
        repo1 = PersistentExpenseRepository(db_path=self.db_path, seed_demo_data=True)
        repo1.append_session_message(
            session_id="sess-persist-1",
            user_id="emp-alex-01",
            role="user",
            content="Submitted expense with email alex@example.com",
        )
        repo1.save_session_summary(
            session_id="sess-persist-1",
            user_id="emp-alex-01",
            summary="Compacted summary of 5 turns.",
            compacted_count=5,
        )
        repo1.close()

        # Re-open fresh connection simulating container restart
        repo2 = PersistentExpenseRepository(db_path=self.db_path, seed_demo_data=False)
        msgs = repo2.get_session_messages("sess-persist-1")
        summary = repo2.get_session_summary("sess-persist-1")
        repo2.close()

        self.assertEqual(len(msgs), 1)
        self.assertIn("[REDACTED_EMAIL]", msgs[0]["content"])
        self.assertNotIn("alex@example.com", msgs[0]["content"])
        self.assertEqual(summary, "Compacted summary of 5 turns.")

    def test_persistent_policy_vector_store_retrieves_relevant_clauses(self) -> None:
        store = PolicyVectorStore(db_path=self.vec_path)
        meal_hits = store.search("daily meals per diem cap San Francisco", top_k=2)
        receipt_hits = store.search("itemized receipt missing over 25 dollars", top_k=2)
        store.close()

        self.assertTrue(any(h["clause_id"] == "POL-FIN-003" for h in meal_hits))
        self.assertTrue(any(h["clause_id"] == "POL-FIN-002" for h in receipt_hits))

    async def test_async_memory_consolidation_is_non_blocking_and_scrubs_pii(self) -> None:
        repo = PersistentExpenseRepository(db_path=self.db_path, seed_demo_data=False)
        consolidator = AsyncMemoryConsolidator(
            repository=repo,
            simulated_io_delay_s=0.12,
        )

        try:
            t0 = time.perf_counter()
            scheduled = consolidator.enqueue_non_blocking(
                MemoryConsolidationJob(
                    user_id="emp-maya-02",
                    session_id="sess-async-1",
                    events=[
                        {
                            "role": "user",
                            "content": (
                                "Employee emp-maya-02 in department sales usually travels "
                                "to Chicago; contact maya@example.com SSN 987-65-4321."
                            ),
                        }
                    ],
                )
            )
            enqueue_elapsed = time.perf_counter() - t0

            # Enqueue must return almost instantaneously without blocking on 120ms I/O
            self.assertTrue(scheduled)
            self.assertLess(enqueue_elapsed, 0.05)

            await consolidator.flush(timeout=3.0)
            self.assertEqual(consolidator.processed_jobs, 1)

            memories = repo.list_memories("emp-maya-02")
            self.assertEqual(len(memories), 1)
            self.assertNotIn("987-65-4321", memories[0]["fact"])
            self.assertNotIn("maya@example.com", memories[0]["fact"])
            self.assertIn("[REDACTED_SSN]", memories[0]["fact"])
        finally:
            await consolidator.shutdown()
            repo.close()


if __name__ == "__main__":
    unittest.main()
