"""Работа с состоянием диалога и историей сообщений.

Агент не хранит историю и сессии: и то, и другое передаёт backend, а агент возвращает
обновлённый `AgentState`.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from agent.schemas import AgentState, CurrentTopic, Message, SearchPlan

log = logging.getLogger(__name__)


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


def _same_title(left: str, right: str) -> bool:
    return " ".join(left.lower().split()) == " ".join(right.lower().split())


def apply_plan_to_state(previous: AgentState, plan: SearchPlan) -> AgentState:
    """Обновить состояние по результату анализа сообщения.

    Правила:
      * план сбросил тему (общий вопрос вне темы) — состояние очищается;
      * LLM не вернула тему — старая тема (и её `process_id`) сохраняется;
      * LLM вернула ту же тему без `process_id` — сохраняется старый `process_id`;
      * LLM вернула новую тему — состояние переключается на неё (с её `process_id`, если он есть).
    """
    if plan.reset_topic:
        return AgentState()
    planned = plan.current_topic
    if planned is None:
        return previous.model_copy(deep=True)

    prev_topic = previous.current_topic
    process_id = planned.process_id
    if process_id is None and prev_topic is not None and _same_title(prev_topic.title, planned.title):
        process_id = prev_topic.process_id
        log.debug("Тема не изменилась, сохраняю process_id=%s", process_id)

    topic = CurrentTopic(title=planned.title, process_id=process_id)
    if prev_topic is not None and (prev_topic.title, prev_topic.process_id) == (topic.title, topic.process_id):
        return previous.model_copy(deep=True)
    return AgentState(current_topic=topic)
