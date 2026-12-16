"""Ядро диалогового RAG-агента по документации 1С:ERP.

Публичный интерфейс:
    from agent import DocAgent, warmup
    warmup()  # один раз при старте backend'а: греет модель эмбеддингов
    agent = DocAgent()
    result = await agent.process_message(message, history=..., state=...)
"""

from agent.agent import DocAgent, warmup
from agent.config import AgentSettings
from agent.errors import (
    AgentConfigError,
    AgentError,
    AgentLLMError,
)
from agent.schemas import (
    AgentResult,
    AgentState,
    Attachment,
    CurrentTopic,
    Message,
    ProcessRef,
    SearchPlan,
)

__all__ = [
    "AgentConfigError",
    "AgentError",
    "AgentLLMError",
    "AgentResult",
    "AgentSettings",
    "AgentState",
    "Attachment",
    "CurrentTopic",
    "DocAgent",
    "Message",
    "ProcessRef",
    "SearchPlan",
    "warmup",
]
