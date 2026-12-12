"""Context & Memory package: compaction, persistent SQLite store, vector store, and async consolidation."""

from .async_consolidator import (
    AsyncMemoryConsolidator,
    MemoryConsolidationJob,
    get_memory_consolidator,
    schedule_async_memory_consolidation,
)
from .compaction import (
    CompactionResult,
    SlidingWindowTokenCompactor,
    build_adk_compaction_config,
    build_adk_context_cache_config,
    estimate_token_count,
)
from .persistent_store import (
    PersistentExpenseRepository,
    get_expense_repository,
    set_expense_repository,
)
from .vector_store import (
    DEFAULT_POLICY_CORPUS,
    PolicyDocument,
    PolicyVectorStore,
    build_vertex_ai_search_tool,
    get_policy_vector_store,
)

__all__ = [
    "AsyncMemoryConsolidator",
    "CompactionResult",
    "DEFAULT_POLICY_CORPUS",
    "MemoryConsolidationJob",
    "PersistentExpenseRepository",
    "PolicyDocument",
    "PolicyVectorStore",
    "SlidingWindowTokenCompactor",
    "build_adk_compaction_config",
    "build_adk_context_cache_config",
    "build_vertex_ai_search_tool",
    "estimate_token_count",
    "get_expense_repository",
    "get_memory_consolidator",
    "get_policy_vector_store",
    "schedule_async_memory_consolidation",
    "set_expense_repository",
]
