"""LLM №1: анализ сообщения пользователя и построение `SearchPlan`."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

from agent import tracing
from agent.catalog import ProcessCatalog
from agent.config import AgentSettings
from agent.errors import AgentLLMError
from agent.llm import LLMClient
from agent.prompts import ANALYZER_REPAIR_TEMPLATE, ANALYZER_SYSTEM, ANALYZER_USER_TEMPLATE
from agent.schemas import AgentState, Message, ProcessRef, SearchPlan

log = logging.getLogger(__name__)

MAX_QUERIES = 3


def format_history(history: Sequence[Message]) -> str:
    """История диалога в виде текста «роль: сообщение»."""
    if not history:
        return "(история пуста)"
    role_names = {"user": "Пользователь", "assistant": "Консультант", "system": "Система"}
    return "\n".join(f"{role_names.get(m.role, m.role)}: {m.content}" for m in history)


def format_process_catalog(catalog: Sequence[ProcessRef]) -> str:
    """Каталог процессов документации в виде «id — название»."""
    if not catalog:
        return "(каталог пуст)"
    return "\n".join(f"{ref.id} — {ref.title}" for ref in catalog)


def build_analyzer_user_prompt(
    message: str,
    history: Sequence[Message],
    state: AgentState,
    catalog: Sequence[ProcessRef],
) -> str:
    return ANALYZER_USER_TEMPLATE.format(
        state=json.dumps(state.to_dict(), ensure_ascii=False),
        catalog=format_process_catalog(catalog),
        history=format_history(history),
        message=message,
    )


async def build_search_plan(
    message: str,
    history: Sequence[Message],
    state: AgentState,
    *,
    llm: LLMClient,
    settings: AgentSettings,
    process_catalog: ProcessCatalog,
) -> SearchPlan:
    """Запросить у LLM план поиска и провалидировать его; при ошибке — одна попытка исправления."""
    catalog = process_catalog()
    base_prompt = build_analyzer_user_prompt(message, history, state, catalog)
    with tracing.span(
        "analyzer",
        input={
            "message": message,
            "history": [m.model_dump() for m in history],
            "state": state.to_dict(),
            "catalog_size": len(catalog),
        },
        metadata={"llm_model": settings.llm_model},
    ) as node:
        raw = await llm.complete_json(ANALYZER_SYSTEM, base_prompt)
        try:
            plan = parse_search_plan(raw, catalog)
        except AgentLLMError as first_error:
            log.warning("План поиска не прошёл проверку: %s — повторяю запрос", first_error)
            repair_prompt = ANALYZER_REPAIR_TEMPLATE.format(base=base_prompt, error=first_error)
            raw_retry = await llm.complete_json(ANALYZER_SYSTEM, repair_prompt)
            plan = parse_search_plan(raw_retry, catalog)
        node.update(output={"plan": plan.model_dump()})
        return plan


def parse_search_plan(raw_text: str, catalog: Sequence[ProcessRef]) -> SearchPlan:
    """Распарсить ответ LLM в `SearchPlan` и привести его к реальному каталогу процессов."""
    payload = load_json_object(raw_text)
    normalized = _normalize_payload(payload, catalog)
    try:
        plan = SearchPlan.model_validate(normalized)
    except Exception as exc:  # noqa: BLE001 — ошибка валидации ответа LLM
        raise AgentLLMError(f"Некорректный план поиска от LLM: {exc}") from exc
    plan.queries = plan.queries[:MAX_QUERIES]
    return plan


def load_json_object(raw_text: str) -> dict[str, Any]:
    """Достать JSON-объект из ответа LLM (допускаются markdown-обёртки и текст вокруг)."""
    text = raw_text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        text = text[start : end + 1]
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AgentLLMError(f"LLM вернула не JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise AgentLLMError("LLM вернула JSON не в виде объекта")
    return payload


def _normalize_payload(payload: dict[str, Any], catalog: Sequence[ProcessRef]) -> dict[str, Any]:
    """Проверить process_id по каталогу и согласовать тему с процессом."""
    known = {ref.id: ref.title for ref in catalog}
    data = dict(payload)

    reset_topic = _as_bool(data.get("reset_topic"))
    data["reset_topic"] = reset_topic

    process_id = _as_int_or_none(data.get("process_id"))
    if process_id is not None and process_id not in known:
        log.warning("LLM выбрала несуществующий process_id=%s — игнорирую", process_id)
        process_id = None

    topic = None if reset_topic else _normalize_topic(data.get("current_topic"), known)
    if topic is None and not reset_topic and process_id is not None:
        topic = {"title": known[process_id], "process_id": process_id}
    if process_id is None and topic is not None:
        process_id = topic["process_id"]

    data["current_topic"] = topic
    data["process_id"] = process_id
    data["depth"] = str(data.get("depth") or "step").strip().lower()
    data["attach_document"] = _as_bool(data.get("attach_document"))
    return data


def _normalize_topic(raw_topic: Any, known: dict[int, str]) -> dict[str, Any] | None:
    """Согласовать тему диалога с каталогом процессов; вернуть None, если темы нет.

    Если LLM назвала тему, но не указала её процесс (или указала процесс другого названия),
    тема привязывается к процессу из каталога по названию, а не к произвольному process_id.
    """
    if not isinstance(raw_topic, dict):
        raw_topic = {}

    title = str(raw_topic.get("title") or "").strip()
    topic_process_id = _as_int_or_none(raw_topic.get("process_id"))
    if topic_process_id is not None and topic_process_id not in known:
        log.warning("LLM указала несуществующий process_id темы=%s — игнорирую", topic_process_id)
        topic_process_id = None
    if title:
        catalog_process_id = _find_process_id_by_title(known, title)
        if catalog_process_id is not None:
            if topic_process_id is not None and topic_process_id != catalog_process_id:
                log.warning(
                    "process_id темы=%s не соответствует названию «%s» — беру process_id=%s из каталога",
                    topic_process_id,
                    title,
                    catalog_process_id,
                )
            topic_process_id = catalog_process_id
    if not title and topic_process_id is not None:
        title = known[topic_process_id]
    if not title:
        return None
    return {"title": title, "process_id": topic_process_id}


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "да"}
    return bool(value)


def _as_int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _find_process_id_by_title(known: dict[int, str], title: str) -> int | None:
    normalized = " ".join(title.lower().split())
    for process_id, process_title in known.items():
        if " ".join(process_title.lower().split()) == normalized:
            return process_id
    return None
