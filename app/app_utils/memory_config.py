"""Shared Vertex AI Memory Bank configuration for Agent Runtime and Cloud Run.

Declares managed and custom memory topics extracted asynchronously across sessions
so Expense Sentinel remembers employee department context, travel preferences,
and recurring policy exceptions without retaining raw PII.
"""

from __future__ import annotations

from typing import Any


def build_memory_bank_config() -> Any | None:
    """Build Vertex AI ``ReasoningEngineContextSpecMemoryBankConfig`` if SDK is installed."""
    try:
        from vertexai._genai.types import (  # type: ignore[import-untyped]
            ManagedTopicEnum,
            MemoryBankCustomizationConfig,
            MemoryBankCustomizationConfigMemoryTopic,
            MemoryBankCustomizationConfigMemoryTopicCustomMemoryTopic,
            MemoryBankCustomizationConfigMemoryTopicManagedMemoryTopic,
            ReasoningEngineContextSpecMemoryBankConfig,
        )
    except ImportError:
        return None

    return ReasoningEngineContextSpecMemoryBankConfig(
        customization_configs=[
            MemoryBankCustomizationConfig(
                memory_topics=[
                    MemoryBankCustomizationConfigMemoryTopic(
                        managed_memory_topic=MemoryBankCustomizationConfigMemoryTopicManagedMemoryTopic(
                            managed_topic_enum=ManagedTopicEnum.USER_PREFERENCES,
                        ),
                    ),
                    MemoryBankCustomizationConfigMemoryTopic(
                        managed_memory_topic=MemoryBankCustomizationConfigMemoryTopicManagedMemoryTopic(
                            managed_topic_enum=ManagedTopicEnum.EXPLICIT_INSTRUCTIONS,
                        ),
                    ),
                    MemoryBankCustomizationConfigMemoryTopic(
                        managed_memory_topic=MemoryBankCustomizationConfigMemoryTopicManagedMemoryTopic(
                            managed_topic_enum=ManagedTopicEnum.KEY_CONVERSATION_DETAILS,
                        ),
                    ),
                    MemoryBankCustomizationConfigMemoryTopic(
                        custom_memory_topic=MemoryBankCustomizationConfigMemoryTopicCustomMemoryTopic(
                            label="expense_policy_exceptions",
                            description=(
                                "Approved expense policy exceptions, recurring department "
                                "cost-center preferences, and prior manager review guidance "
                                "(excluding raw PII such as SSNs, emails, or card numbers)."
                            ),
                        ),
                    ),
                ],
            ),
        ],
    )
