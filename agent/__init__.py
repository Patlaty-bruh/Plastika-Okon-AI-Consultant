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
    AgentResponse,
    AgentResult,
    AgentState,
    AnalysisResponse,
    Attachment,
    ClarificationContext,
    ContentBlock,
    CurrentTopic,
    ImageAsset,
    ImageBlock,
    Message,
    ProcessRef,
    RoutingInfo,
    SearchPlan,
    SelectedStep,
    SelectedTopic,
    StepOption,
    TextBlock,
    TopicOption,
)

__all__ = [
    "AgentConfigError",
    "AgentError",
    "AgentLLMError",
    "AgentResponse",
    "AgentResult",
    "AgentSettings",
    "AgentState",
    "AnalysisResponse",
    "Attachment",
    "ClarificationContext",
    "ContentBlock",
    "CurrentTopic",
    "DocAgent",
    "ImageAsset",
    "ImageBlock",
    "Message",
    "ProcessRef",
    "RoutingInfo",
    "SearchPlan",
    "SelectedStep",
    "SelectedTopic",
    "StepOption",
    "TextBlock",
    "TopicOption",
    "warmup",
]
