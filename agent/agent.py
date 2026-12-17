"""Публичный интерфейс ядра агента: `DocAgent.process_message(...)`."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

from agent import metrics, tracing
from agent.analyzer import build_search_plan
from agent.catalog import ProcessCatalog, get_process_catalog
from agent.config import AgentSettings
from agent.executor import (
    RetrievalCall,
    build_attachments,
    compose_not_found_message,
    execute_plan,
)
from agent.llm import DeepSeekLLM
from agent.response_generator import generate_answer, generate_smalltalk_answer
from agent.schemas import AgentMetrics, AgentResult, AgentState, CurrentTopic, Message
from agent.state import apply_plan_to_state, normalize_history, normalize_state
from rag1c.config import Settings
from rag1c.embeddings import warmup_embeddings
from rag1c.retrieval import retrieve

log = logging.getLogger(__name__)

DEFAULT_CLARIFICATION = "Уточните, пожалуйста, о каком процессе или операции в 1С идёт речь."
DEFAULT_TIMEOUT_MESSAGE = (
    "Сервис не ответил вовремя. Попробуйте повторить вопрос — если ошибка повторяется, "
    "сообщите администратору."
)


def warmup(settings: Settings | None = None) -> None:
    """Прогреть модель эмбеддингов при старте приложения.

    Вызывать один раз при запуске backend'а: без прогрева первый запрос ~14 с грузит модель.
    """
    warmup_embeddings(settings)


class DocAgent:
    """Ядро диалогового RAG-агента по документации 1С:ERP.

    Агент не хранит историю и сессии: backend передаёт сообщение, историю (последние сообщения)
    и состояние диалога, а получает `AgentResult` с обновлённым состоянием.

    Порядок обработки сообщения:
      1. LLM №1 (`analyzer`) — анализ сообщения и план поиска `SearchPlan`.
      2. Если нужен уточняющий вопрос — вернуть `clarification` (без поиска и LLM №2).
      3. Если поиск не нужен — LLM №2 отвечает без документации (`success`).
      4. Иначе `executor` ищет материалы по плану; если в рамках процесса ничего не нашлось —
         поиск повторяется по всей документации; ничего не нашлось — `not_found`.
      5. LLM №2 (`response_generator`) пишет ответ по найденным материалам; если она ответила
         `found=false` — `not_found` без вложений, иначе `success`.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        agent_settings: AgentSettings | None = None,
        *,
        llm: Any = None,
        retrieval: RetrievalCall = retrieve,
        process_catalog: ProcessCatalog | None = None,
    ) -> None:
        self._settings = settings or Settings()
        self._agent_settings = agent_settings or AgentSettings()
        self._llm = llm or DeepSeekLLM(self._agent_settings)
        tracing.configure_tracing(self._agent_settings)
        self._retrieval = retrieval
        self._process_catalog: ProcessCatalog = process_catalog or (
            lambda: get_process_catalog(self._settings)
        )

    async def process_message(
        self,
        message: str,
        history: Sequence["Message | dict[str, Any]"] | None = None,
        state: "AgentState | dict[str, Any] | None" = None,
    ) -> AgentResult:
        """Обработать новое сообщение пользователя.

        :param message: текст нового сообщения пользователя.
        :param history: история диалога (последние сообщения); агентом не сохраняется.
        :param state: текущее состояние диалога (`AgentState` или dict) либо None.
        :return: `AgentResult` со статусом, текстом, вложениями и обновлённым состоянием.
        """
        timeout = self._agent_settings.message_timeout_seconds
        with tracing.trace(
            "process_message",
            input={
                "message": message,
                "history": _history_for_trace(history),
                "state": _state_for_trace(state),
            },
            # досылаем трассу сразу после ответа, чтобы она сразу появилась в Opik
            flush=True,
        ) as trace_node:
            with metrics.collect_metrics() as collector:
                timed_out = False
                try:
                    async with asyncio.timeout(timeout):
                        result = await self._process_message(message, history, state)
                except TimeoutError:
                    log.error("Обработка сообщения превысила лимит %s с", timeout)
                    result = AgentResult(
                        status="not_found",
                        message=DEFAULT_TIMEOUT_MESSAGE,
                        state=normalize_state(state),
                    )
                    timed_out = True
                    trace_node.update(metadata={"timeout": True, "timeout_seconds": timeout})
                result.metrics = AgentMetrics(
                    model=self._agent_settings.llm_model,
                    llm_calls=collector.llm_calls,
                    llm_sec=round(collector.llm_sec, 4),
                    database_sec=round(collector.database_sec, 4),
                    tokens_in=collector.tokens_in,
                    tokens_out=collector.tokens_out,
                    chunks_found=collector.chunks_found,
                    steps_found=collector.steps_found,
                    processes_found=collector.processes_found,
                    opik_trace_id=tracing.current_trace_id(),
                    timed_out=timed_out,
                )
            trace_node.update(output=result.to_dict())
            return result

    async def _process_message(
        self,
        message: str,
        history: Sequence["Message | dict[str, Any]"] | None = None,
        state: "AgentState | dict[str, Any] | None" = None,
    ) -> AgentResult:
        """Основная обработка сообщения (без внешнего ограничения времени)."""
        text = (message or "").strip()
        if not text:
            raise ValueError("Пустое сообщение пользователя")

        messages = normalize_history(history, limit=self._agent_settings.history_limit)
        previous_state = normalize_state(state)

        # Шаг 1: анализ сообщения (LLM №1) и обновление состояния диалога.
        plan = await build_search_plan(
            text,
            messages,
            previous_state,
            llm=self._llm,
            settings=self._agent_settings,
            process_catalog=self._process_catalog,
        )
        new_state = apply_plan_to_state(previous_state, plan)
        log.info(
            "План поиска: needs_rag=%s, needs_clarification=%s, depth=%s, process_id=%s, queries=%d",
            plan.needs_rag,
            plan.needs_clarification,
            plan.depth,
            plan.process_id,
            len(plan.queries),
        )

        # Шаг 2: уточняющий вопрос — поиск и ответ по документации не нужны.
        if plan.needs_clarification:
            return AgentResult(
                status="clarification",
                message=plan.clarification_question or DEFAULT_CLARIFICATION,
                state=new_state,
            )

        # Шаг 3: вопрос без поиска по документации (приветствие, благодарность и т.п.).
        if not plan.needs_rag:
            answer = await generate_smalltalk_answer(text, messages, llm=self._llm)
            return AgentResult(status="success", message=answer, state=new_state)

        # Шаг 4: поиск по документации. Если в рамках выбранного процесса ничего не нашлось,
        # повторяем поиск по всей документации: тема могла быть определена неверно.
        execution = await self._execute(plan)
        fallback_topic: CurrentTopic | None = None
        if execution.status != "success" and plan.process_id is not None:
            log.info(
                "В рамках process_id=%s ничего не найдено — ищу по всей документации",
                plan.process_id,
            )
            global_plan = plan.model_copy(update={"process_id": None})
            with tracing.span(
                "fallback_global_search",
                input={"process_id": plan.process_id, "queries": list(plan.queries)},
                metadata={"reason": f"scoped search: {execution.status}"},
            ) as fallback_node:
                execution = await self._execute(global_plan)
                fallback_node.update(
                    output={"status": execution.status, "processes": len(execution.processes)}
                )
            if execution.status == "success" and execution.processes:
                top = max(execution.processes, key=lambda p: p.similarity)
                fallback_topic = CurrentTopic(title=top.title, process_id=top.id)
        if execution.status != "success":
            return AgentResult(
                status="not_found",
                message=compose_not_found_message(),
                state=new_state,
            )

        # Шаг 5: ответ по найденным материалам (LLM №2) и вложения.
        answer = await generate_answer(text, messages, plan, execution, llm=self._llm)
        if not answer.found:
            return AgentResult(status="not_found", message=answer.text, state=new_state)
        if fallback_topic is not None:
            log.info("Тема уточнена по результатам общего поиска: %s", fallback_topic.title)
            new_state = AgentState(current_topic=fallback_topic)
        # Исходный документ прикладываем только к ответу о процессе в целом (plan.attach_document):
        # в уточняющих вопросах по шагам и деталям тот же документ повторно не нужен.
        max_source_files = (
            self._agent_settings.max_source_files_in_answer if plan.attach_document else 0
        )
        attachments = build_attachments(
            execution,
            max_image_steps=self._agent_settings.max_image_steps_in_answer,
            max_source_files=max_source_files,
            settings=self._settings,
        )
        return AgentResult(
            status="success",
            message=answer.text,
            attachments=attachments,
            state=new_state,
        )

    async def _execute(self, plan: Any) -> Any:
        """Выполнить поиск по плану и записать время БД и количество найденного в метрики."""
        with metrics.timer() as measured:
            execution = await execute_plan(plan, settings=self._settings, retrieval=self._retrieval)
        metrics.add_database_time(measured.elapsed)
        metrics.set_found(len(execution.chunks), len(execution.steps), len(execution.processes))
        return execution


def _history_for_trace(history: Sequence["Message | dict[str, Any]"] | None) -> list[dict[str, Any]]:
    """История диалога для входных данных трассы (без падения на невалидных элементах)."""
    items: list[dict[str, Any]] = []
    for item in history or []:
        if isinstance(item, Message):
            items.append(item.model_dump())
        elif isinstance(item, dict):
            items.append(item)
        else:
            items.append({"content": str(item)})
    return items


def _state_for_trace(state: "AgentState | dict[str, Any] | None") -> dict[str, Any] | None:
    """Состояние диалога для входных данных трассы."""
    if isinstance(state, AgentState):
        return state.to_dict()
    if isinstance(state, dict):
        return state
    return None
