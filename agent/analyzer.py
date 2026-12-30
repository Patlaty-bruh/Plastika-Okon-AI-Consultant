"""Первый LLM-вызов: анализ запроса пользователя → `AnalysisResponse`.

LLM выбирает одно из действий:
    answer        — запрос понятен, есть `search_plan` (глубина, процесс, запросы поиска);
    clarification — тема неоднозначна, предлагает варианты тем (`topic_options`) из каталога;
    no_rag        — поиск по документации не нужен (приветствие, вопрос не про 1С и т.п.).

LLM не придумывает процессы: все `process_id` из ответа сверяются с каталогом процессов из БД.
"""

from __future__ import annotations

import json
import logging
import re

from agent import tracing
from agent.errors import AgentLLMError
from agent.schemas import (
    AgentState,
    AnalysisResponse,
    ClarificationContext,
    CurrentTopic,
    Message,
    ProcessRef,
    SearchPlan,
    SelectedTopic,
    TopicOption,
)
from agent.llm import LLMClient
from agent.prompts import (
    ANALYZER_REPAIR_TEMPLATE,
    ANALYZER_SYSTEM,
    ANALYZER_USER_TEMPLATE,
    CLARIFICATION_HINT,
    SELECTED_TOPIC_HINT,
)
from agent.config import AgentSettings
from agent.state import trim_history

log = logging.getLogger(__name__)

MAX_QUERIES = 3
MAX_TOPIC_OPTIONS = 10
DEFAULT_CLARIFICATION_MESSAGE = "Уточните, пожалуйста, о каком процессе или операции в 1С идёт речь?"
JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def format_history(history: list[Message]) -> str:
    if not history:
        return "(пусто)"
    lines = []
    for message in history:
        role = "Пользователь" if message.role == "user" else "Ассистент"
        lines.append(f"{role}: {message.content}")
    return "\n".join(lines)


def format_process_catalog(catalog: list[ProcessRef]) -> str:
    if not catalog:
        return "(каталог пуст)"
    return "\n".join(f"{process.id} — {process.title}" for process in catalog)


def build_analyzer_user_prompt(
    message: str,
    history: list[Message],
    state: dict,
    catalog: list[ProcessRef],
    *,
    selected_topic: SelectedTopic | None = None,
    clarification: ClarificationContext | None = None,
) -> str:
    selected_block = ""
    if selected_topic is not None:
        selected_block = SELECTED_TOPIC_HINT.format(
            title=selected_topic.title, process_id=selected_topic.process_id
        ) + "\n"
    clarification_block = ""
    if clarification is not None:
        clarification_block = CLARIFICATION_HINT.format(
            original_message=clarification.original_message,
            clarification_message=clarification.clarification_message or "",
        ) + "\n"
    return ANALYZER_USER_TEMPLATE.format(
        state=json.dumps(state, ensure_ascii=False),
        catalog=format_process_catalog(catalog),
        history=format_history(history),
        selected_topic_block=selected_block,
        clarification_block=clarification_block,
        message=message,
    )


def load_json_object(raw_text: str) -> dict:
    """Достать JSON-объект из ответа LLM (снять markdown-ограждения, найти `{...}`)."""
    text = (raw_text or "").strip()
    if not text:
        raise AgentLLMError("LLM вернула пустой ответ")
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        match = JSON_OBJECT_RE.search(text)
        if not match:
            raise AgentLLMError("LLM вернула не JSON") from None
        try:
            payload = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise AgentLLMError(f"LLM вернула некорректный JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise AgentLLMError("LLM вернула JSON, но не объект")
    return payload


def _as_bool(value: object) -> bool:
    return value if isinstance(value, bool) else False


def _as_process_id(value: object, known: dict[int, str]) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value in known else None


def _parse_depth(value: object) -> str:
    depth = str(value or "step").strip().lower()
    return depth if depth in ("overview", "step", "detail") else "step"


def _parse_queries(raw: object, fallback_query: str | None) -> list[str]:
    queries: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                queries.append(item.strip())
    queries = queries[:MAX_QUERIES]
    if not queries and fallback_query and fallback_query.strip():
        queries = [fallback_query.strip()]
    return queries


def _parse_topic_options(raw: object, known: dict[int, str]) -> list[TopicOption]:
    options: list[TopicOption] = []
    seen: set[int] = set()
    if not isinstance(raw, list):
        return options
    for item in raw:
        if not isinstance(item, dict):
            continue
        process_id = _as_process_id(item.get("process_id"), known)
        if process_id is None or process_id in seen:
            continue
        seen.add(process_id)
        # название берём из каталога, а не из ответа LLM
        options.append(TopicOption(process_id=process_id, title=known[process_id]))
        if len(options) >= MAX_TOPIC_OPTIONS:
            break
    return options


def parse_analysis(
    raw_text: str,
    catalog: list[ProcessRef],
    *,
    selected_topic: SelectedTopic | None = None,
    fallback_query: str | None = None,
) -> AnalysisResponse:
    """Разобрать и нормализовать ответ LLM №1; `AgentLLMError` → повтор с repair-шаблоном."""
    data = load_json_object(raw_text)
    known = {process.id: process.title for process in catalog}
    fallback = fallback_query if fallback_query is not None else ""

    status = str(data.get("status") or "").strip().lower()
    selected_pid: int | None = None
    if selected_topic is not None:
        if selected_topic.process_id in known:
            selected_pid = selected_topic.process_id
        else:
            log.warning(
                "Выбранная тема process_id=%s отсутствует в каталоге — игнорируется",
                selected_topic.process_id,
            )
    if selected_pid is not None:
        # пользователь уже выбрал тему кнопкой — принудительно идём в поиск по ней
        status = "answer"
        plan_raw = data.get("search_plan")
        plan_raw = dict(plan_raw) if isinstance(plan_raw, dict) else {}
        plan_raw["process_id"] = selected_pid
        data = {**data, "search_plan": plan_raw}
    if status not in ("answer", "clarification", "no_rag"):
        raise AgentLLMError(f"LLM вернула неизвестный статус анализа: {status!r}")

    if status == "no_rag":
        answer = data.get("answer")
        answer = answer.strip() if isinstance(answer, str) else None
        return AnalysisResponse(status="no_rag", answer=answer or None)

    if status == "clarification":
        options = _parse_topic_options(data.get("topic_options"), known)
        message = str(data.get("clarification_message") or "").strip()
        if options:
            return AnalysisResponse(
                status="clarification",
                clarification_message=message or DEFAULT_CLARIFICATION_MESSAGE,
                topic_options=options,
            )
        # вариантов нет — показывать кнопки нечего, переходим к обычному поиску
        log.info("Анализ: clarification без валидных topic_options → поиск по запросу пользователя")
        return AnalysisResponse(
            status="answer",
            search_plan=SearchPlan(depth="step", process_id=None, queries=_parse_queries(None, fallback or message)),
        )

    plan_raw = data.get("search_plan")
    plan_raw = plan_raw if isinstance(plan_raw, dict) else {}
    process_id = _as_process_id(plan_raw.get("process_id"), known)
    if selected_pid is not None:
        process_id = selected_pid
    queries = _parse_queries(plan_raw.get("queries"), fallback or None)
    if not queries:
        raise AgentLLMError("LLM вернула answer без поисковых запросов")
    plan = SearchPlan(
        depth=_parse_depth(plan_raw.get("depth")),
        process_id=process_id,
        queries=queries,
        attach_document=_as_bool(plan_raw.get("attach_document")),
    )
    return AnalysisResponse(status="answer", search_plan=plan)


async def build_analysis(
    message: str,
    history: list[Message],
    state: AgentState | CurrentTopic | None,
    *,
    llm: LLMClient,
    settings: AgentSettings,
    process_catalog: list[ProcessRef],
    selected_topic: SelectedTopic | None = None,
    clarification: ClarificationContext | None = None,
) -> AnalysisResponse:
    """Вызвать LLM №1 и вернуть нормализованный `AnalysisResponse`."""
    if state is None:
        state_dict = {"current_topic": None}
    elif isinstance(state, AgentState):
        state_dict = state.model_dump()
    else:
        state_dict = {"current_topic": state.model_dump()}
    prompt_history = trim_history(
        history,
        max_messages=settings.history_analyzer_max_messages,
        max_chars=settings.history_analyzer_max_chars,
        max_message_chars=settings.history_message_max_chars,
    )
    user_prompt = build_analyzer_user_prompt(
        message,
        prompt_history,
        state_dict,
        process_catalog,
        selected_topic=selected_topic,
        clarification=clarification,
    )
    with tracing.span(
        "analyzer",
        input={
            "message": message,
            "history": [m.model_dump() for m in prompt_history],
            "state": state_dict,
            "catalog_size": len(process_catalog),
            "selected_topic": selected_topic.model_dump() if selected_topic else None,
            "clarification": clarification.model_dump() if clarification else None,
        },
        metadata={"llm_model": settings.llm_model},
    ) as node:
        try:
            raw = await llm.complete_json(ANALYZER_SYSTEM, user_prompt)
            try:
                analysis = parse_analysis(
                    raw, process_catalog, selected_topic=selected_topic, fallback_query=message
                )
            except AgentLLMError as first_error:
                log.warning("Анализ: ответ LLM не прошёл проверку (%s), повтор", first_error)
                repaired = ANALYZER_REPAIR_TEMPLATE.format(base=user_prompt, error=first_error)
                raw = await llm.complete_json(ANALYZER_SYSTEM, repaired)
                analysis = parse_analysis(
                    raw, process_catalog, selected_topic=selected_topic, fallback_query=message
                )
        except AgentLLMError as exc:
            node.update(output={"error": str(exc)})
            raise
        node.update(output={"analysis": analysis.model_dump()})
        return analysis
