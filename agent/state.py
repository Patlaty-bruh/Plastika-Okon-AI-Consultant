"""Работа с состоянием диалога и историей сообщений.

Агент не хранит историю и сессии: и то, и другое передаёт backend, а агент возвращает
обновлённый `AgentState`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from agent.schemas import AgentState, CurrentTopic, Message, SelectedTopic


def normalize_history(
    history: Sequence["Message | dict[str, Any]"] | None,
    *,
    limit: int,
) -> list[Message]:
    """Привести историю к списку `Message` и оставить только последние `limit` сообщений."""
    if not history:
        return []
    messages = [Message.from_raw(item) for item in history]
    if limit > 0:
        messages = messages[-limit:]
    return messages


def normalize_state(raw: "AgentState | dict[str, Any] | None") -> AgentState:
    """Принять состояние из backend'а в виде `AgentState`, dict или None."""
    if raw is None:
        return AgentState()
    if isinstance(raw, AgentState):
        return raw.model_copy(deep=True)
    if isinstance(raw, dict):
        return AgentState.model_validate(raw)
    raise TypeError(f"Состояние должно быть AgentState, dict или None, получено {type(raw).__name__}")


def apply_selected_topic(selected: SelectedTopic) -> AgentState:
    """Состояние после выбора темы кнопкой или подтверждения темы агентом."""
    return AgentState(current_topic=CurrentTopic(title=selected.title, process_id=selected.process_id))
