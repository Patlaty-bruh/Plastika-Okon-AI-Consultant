"""Публичный интерфейс ядра агента: `DocAgent.process_message(...)` и потоковый режим."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

from agent import metrics, tracing
from agent.analyzer import build_analysis
from agent.catalog import (
    ProcessCatalog,
    get_process_catalog,
    load_process_step_items,
    load_process_step_options,
)
from agent.config import AgentSettings
from agent.errors import AgentError, AgentLLMError
from agent.executor import (
    ExecutionResult,
    RetrievalCall,
    build_attachments,
    compose_not_found_message,
    execute_plan,
)
from agent.llm import DeepSeekLLM
from agent.response_generator import (
    DEFAULT_CLARIFICATION_MESSAGE,
    DEFAULT_NOT_FOUND_ANSWER,
    generate_smalltalk_answer,
    stream_answer_text,
)
from agent.schemas import (
    AgentMetrics,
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
    SearchPlan,
    SelectedStep,
    SelectedTopic,
    StepOption,
    TextBlock,
)
from agent.state import normalize_history, normalize_state, trim_history
from agent.stream_parser import StreamingResponseParser
from agent.validation import (
    MAX_TEXT_BLOCK_CHARS,
    ImageInfo,
    allowed_process_ids,
    allowed_step_ids,
    build_allowed_images,
    validate_agent_response,
)
from rag1c.config import Settings
from rag1c.embeddings import warmup_embeddings
from rag1c.retrieval import retrieve

log = logging.getLogger(__name__)

DEFAULT_CLARIFICATION = DEFAULT_CLARIFICATION_MESSAGE
DEFAULT_TIMEOUT_MESSAGE = (
    "Сервис не ответил вовремя. Попробуйте повторить вопрос — если ошибка повторяется, "
    "сообщите администратору."
)
MAX_RESPONSE_ATTEMPTS = 2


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
      1. LLM №1 (`analyzer`) — `AnalysisResponse`: answer / clarification / no_rag.
      2. clarification — вернуть уточнение с вариантами тем (без поиска и LLM №2).
      3. no_rag — LLM №2 отвечает без документации (`success`, состояние очищается).
      4. answer — `executor` ищет материалы по `SearchPlan`; если в рамках процесса ничего
         не нашлось — поиск повторяется по всей документации; ничего не нашлось — `not_found`.
      5. LLM №2 (`response_generator`, потоково) формирует упорядоченные блоки текст/изображение;
         ответ валидируется; при `not_found` — без вложений.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        agent_settings: AgentSettings | None = None,
        *,
        llm: Any = None,
        retrieval: RetrievalCall = retrieve,
        process_catalog: ProcessCatalog | None = None,
        process_steps: Callable[[int], list[StepOption]] | None = None,
    ) -> None:
        self._settings = settings or Settings()
        self._agent_settings = agent_settings or AgentSettings()
        self._llm = llm or DeepSeekLLM(self._agent_settings)
        tracing.configure_tracing(self._agent_settings)
        self._retrieval = retrieval
        self._process_catalog: ProcessCatalog = process_catalog or (
            lambda: get_process_catalog(self._settings)
        )
        self._process_steps: Callable[[int], list[StepOption]] = process_steps or (
            lambda process_id: load_process_step_items(self._settings, process_id)
        )
        # Глобальные для экземпляра лимиты параллельных вызовов LLM (analyzer / answer+smalltalk)
        self._analyzer_gate = asyncio.Semaphore(
            max(1, int(self._agent_settings.llm_analyzer_max_concurrency))
        )
        self._answer_gate = asyncio.Semaphore(
            max(1, int(self._agent_settings.llm_answer_max_concurrency))
        )

    # ------------------------------------------------------------------ публичные API

    async def process_message(
        self,
        message: str,
        history: Sequence["Message | dict[str, Any]"] | None = None,
        state: "AgentState | dict[str, Any] | None" = None,
        *,
        selected_topic: "SelectedTopic | dict[str, Any] | None" = None,
        selected_step: "SelectedStep | dict[str, Any] | None" = None,
        clarification: "ClarificationContext | dict[str, Any] | None" = None,
    ) -> AgentResult:
        """Обработать новое сообщение пользователя (непотоковый режим)."""
        result: AgentResult | None = None
        async for event in self._run_events(
            message, history, state,
            selected_topic=selected_topic,
            selected_step=selected_step,
            clarification=clarification,
        ):
            if event.get("type") == "result":
                result = AgentResult.model_validate(event["result"])
        if result is None:
            raise AgentError("Агент завершился без результата")
        return result

    async def process_message_stream(
        self,
        message: str,
        history: Sequence["Message | dict[str, Any]"] | None = None,
        state: "AgentState | dict[str, Any] | None" = None,
        *,
        selected_topic: "SelectedTopic | dict[str, Any] | None" = None,
        selected_step: "SelectedStep | dict[str, Any] | None" = None,
        clarification: "ClarificationContext | dict[str, Any] | None" = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Потоковая обработка: события text_start/text_delta/text_end/image и финальный result."""
        async for event in self._run_events(
            message, history, state,
            selected_topic=selected_topic,
            selected_step=selected_step,
            clarification=clarification,
        ):
            yield event

    # ------------------------------------------------------------------ внутренняя логика

    def _normalize_selected(self, raw: Any) -> SelectedTopic | None:
        if raw is None:
            return None
        if isinstance(raw, SelectedTopic):
            return raw
        return SelectedTopic.model_validate(raw)

    def _normalize_selected_step(self, raw: Any) -> SelectedStep | None:
        if raw is None:
            return None
        if isinstance(raw, SelectedStep):
            return raw
        return SelectedStep.model_validate(raw)

    def _normalize_clarification(self, raw: Any) -> ClarificationContext | None:
        if raw is None:
            return None
        if isinstance(raw, ClarificationContext):
            return raw
        return ClarificationContext.model_validate(raw)

    async def _run_events(
        self,
        message: str,
        history: Sequence["Message | dict[str, Any]"] | None,
        state: "AgentState | dict[str, Any] | None",
        *,
        selected_topic: Any = None,
        selected_step: Any = None,
        clarification: Any = None,
    ) -> AsyncIterator[dict[str, Any]]:
        text = (message or "").strip()
        if not text:
            raise ValueError("Пустое сообщение пользователя")
        selected = self._normalize_selected(selected_topic)
        selected_step_obj = self._normalize_selected_step(selected_step)
        clarify_ctx = self._normalize_clarification(clarification)
        timeout = self._agent_settings.message_timeout_seconds

        with tracing.trace(
            "process_message",
            input={
                "message": message,
                "history": _history_for_trace(history),
                "state": _state_for_trace(state),
                "selected_topic": selected.model_dump() if selected else None,
                "selected_step": selected_step_obj.model_dump() if selected_step_obj else None,
                "clarification": clarify_ctx.model_dump() if clarify_ctx else None,
            },
            # досылаем трассу сразу после ответа, чтобы она сразу появилась в Opik
            flush=True,
        ) as trace_node:
            with metrics.collect_metrics() as collector:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + timeout if timeout > 0 else None
                timed_out = False
                result: AgentResult | None = None
                prev_state = normalize_state(state)
                hist = normalize_history(history, limit=self._agent_settings.history_limit)

                try:
                    async for event in self._events_inner(
                        text, hist, prev_state, selected, selected_step_obj, clarify_ctx, deadline
                    ):
                        if event.get("type") == "result":
                            result = AgentResult.model_validate(event["result"])
                            yield event
                        else:
                            yield event
                except TimeoutError:
                    log.error("Обработка сообщения превысила лимит %s с", timeout)
                    timed_out = True
                    trace_node.update(metadata={"timeout": True, "timeout_seconds": timeout})
                    result = AgentResult(
                        status="not_found",
                        message=DEFAULT_TIMEOUT_MESSAGE,
                        state=prev_state,
                    )

                if result is None:
                    raise AgentError("Агент завершился без результата")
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
                yield {"type": "result", "result": result.to_dict()}

    async def _events_inner(
        self,
        text: str,
        hist: Sequence[Message],
        prev_state: AgentState,
        selected: SelectedTopic | None,
        selected_step: SelectedStep | None,
        clarification: ClarificationContext | None,
        deadline: float | None,
    ) -> AsyncIterator[dict[str, Any]]:
        call_timeout = deadline if deadline is not None else None
        try:
            process_catalog = await asyncio.to_thread(self._process_catalog)
        except Exception:  # noqa: BLE001 — без каталога работаем без кнопок и привязки к процессу
            log.warning("Не удалось загрузить каталог процессов", exc_info=True)
            process_catalog = []
        if selected is not None:
            match = next((ref for ref in process_catalog if ref.id == selected.process_id), None)
            if match is None:
                log.warning(
                    "selected_topic process_id=%s отсутствует в каталоге — игнорируется",
                    selected.process_id,
                )
                selected = None
            else:
                selected = SelectedTopic(process_id=match.id, title=match.title)
        if selected_step is not None and process_catalog:
            if not any(ref.id == selected_step.process_id for ref in process_catalog):
                log.warning(
                    "selected_step process_id=%s отсутствует в каталоге — игнорируется",
                    selected_step.process_id,
                )
                selected_step = None
        if selected_step is not None:
            # Шаг выбран кнопкой: план строим сразу, без LLM №1 — работает даже с пустой историей
            queries = [selected_step.title]
            original = (clarification.original_message or "").strip() if clarification else ""
            if original and original.lower() not in selected_step.title.lower():
                queries.append(original)
            analysis = AnalysisResponse(
                status="answer",
                search_plan=SearchPlan(
                    depth="step",
                    process_id=selected_step.process_id,
                    queries=queries,
                    attach_document=False,
                ),
            )
        else:
            async with self._analyzer_gate:
                async with asyncio.timeout_at(call_timeout):
                    analysis = await build_analysis(
                        text,
                        hist,
                        prev_state,
                        llm=self._llm,
                        settings=self._agent_settings,
                        process_catalog=process_catalog,
                        selected_topic=selected,
                        clarification=clarification,
                    )

        if analysis.status == "clarification":
            yield {
                "type": "result",
                "result": _result_dict(
                    AgentResult(
                        status="clarification",
                        message=analysis.clarification_message or DEFAULT_CLARIFICATION,
                        topic_options=analysis.topic_options,
                        state=prev_state,
                    )
                ),
            }
            return

        answer_history = self._trim_answer_history(hist)
        if analysis.status == "no_rag":
            answer = (analysis.answer or "").strip()
            if not answer:
                async with self._answer_gate:
                    async with asyncio.timeout_at(call_timeout):
                        answer = await generate_smalltalk_answer(text, answer_history, llm=self._llm)
            answer = answer.strip() or DEFAULT_NOT_FOUND_ANSWER
            yield {"type": "text_start"}
            yield {"type": "text_delta", "text": answer}
            yield {"type": "text_end", "text": answer}
            yield {
                "type": "result",
                "result": _result_dict(
                    AgentResult(
                        status="success",
                        message=answer,
                        content=[TextBlock(content=answer)],
                        state=AgentState(),
                    )
                ),
            }
            return

        plan = analysis.search_plan or SearchPlan(depth="step", queries=[text])
        if selected is not None:
            plan = plan.model_copy(update={"process_id": selected.process_id})
        if not plan.queries:
            plan = plan.model_copy(update={"queries": [text]})

        execution = await self._execute_with_deadline(plan, call_timeout)
        fallback_topic: CurrentTopic | None = None
        if execution.status != "success" and plan.process_id is not None:
            global_plan = plan.model_copy(update={"process_id": None})
            execution = await self._execute_with_deadline(global_plan, call_timeout)
            if execution.status == "success" and execution.processes:
                top = max(execution.processes, key=lambda p: (p.similarity or 0.0, -p.id))
                fallback_topic = CurrentTopic(title=top.title, process_id=top.id)

        if execution.status != "success":
            new_state = await self._state_after_failure(prev_state, plan, selected)
            yield {
                "type": "result",
                "result": _result_dict(
                    AgentResult(
                        status="not_found",
                        message=compose_not_found_message(),
                        state=new_state,
                    )
                ),
            }
            return

        answer_text = text
        if selected_step is not None and clarification is not None:
            original_message = (clarification.original_message or "").strip()
            if original_message and original_message not in text:
                answer_text = f"{original_message}\n\n{text}"

        async for event in self._stream_answer_events(
            answer_text,
            answer_history,
            plan,
            execution,
            prev_state,
            selected,
            fallback_topic,
            deadline,
            selected_step,
        ):
            yield event

    async def _follow_up_steps(
        self,
        selected_step: SelectedStep | None,
        plan: SearchPlan,
        execution: ExecutionResult,
        fallback_topic: CurrentTopic | None,
        *,
        exclude_current: bool = True,
    ) -> list[StepOption]:
        """Кнопки перехода к остальным шагам процесса (кроме шага, о котором только что рассказали)."""
        target_pid: int | None = None
        if selected_step is not None:
            target_pid = selected_step.process_id
        elif fallback_topic is not None:
            target_pid = fallback_topic.process_id
        elif plan.process_id is not None:
            target_pid = plan.process_id
        else:
            pids = {step.process_id for step in execution.steps}
            if len(pids) == 1:
                target_pid = next(iter(pids))
            else:
                proc_ids = {process.id for process in execution.processes}
                if len(proc_ids) == 1:
                    target_pid = next(iter(proc_ids))
        if target_pid is None:
            return []

        try:
            steps = await asyncio.to_thread(self._process_steps, target_pid)
        except Exception:  # noqa: BLE001 — кнопки не должны ломать ответ
            log.warning("Не удалось загрузить шаги процесса %s", target_pid, exc_info=True)
            return []

        current_order: int | None = None
        current_title: str | None = None
        if exclude_current:
            if selected_step is not None:
                current_order = selected_step.order_number
                current_title = selected_step.title
            elif plan.depth != "overview":
                candidates = [step for step in execution.steps if step.process_id == target_pid]
                if candidates:
                    top = max(
                        candidates,
                        key=lambda step: (step.similarity or 0.0, -step.order_number),
                    )
                    current_order = top.order_number
                    current_title = top.title

        result: list[StepOption] = []
        for step in steps:
            if _is_same_step(step, current_order, current_title):
                continue
            result.append(step)
            if len(result) >= 100:
                break
        return result

    def _trim_answer_history(self, history: Sequence[Message]) -> list[Message]:
        return trim_history(
            history,
            max_messages=self._agent_settings.history_answer_max_messages,
            max_chars=self._agent_settings.history_answer_max_chars,
            max_message_chars=self._agent_settings.history_message_max_chars,
        )

    async def _execute_with_deadline(self, plan: SearchPlan, deadline: float | None) -> ExecutionResult:
        async with asyncio.timeout_at(deadline):
            return await self._execute(plan)

    async def _execute(self, plan: SearchPlan) -> ExecutionResult:
        with metrics.timer() as measured:
            execution = await execute_plan(
                plan,
                settings=self._settings,
                retrieval=self._retrieval,
            )
        metrics.add_database_time(measured.elapsed)
        metrics.set_found(len(execution.chunks), len(execution.steps), len(execution.processes))
        return execution

    async def _state_after_failure(
        self, prev_state: AgentState, plan: SearchPlan, selected: SelectedTopic | None
    ) -> AgentState:
        if selected is not None:
            return AgentState(
                current_topic=CurrentTopic(title=selected.title, process_id=selected.process_id)
            )
        if plan.process_id is not None:
            title = await self._catalog_title(plan.process_id)
            if title:
                return AgentState(
                    current_topic=CurrentTopic(title=title, process_id=plan.process_id)
                )
        return prev_state

    async def _catalog_title(self, process_id: int) -> str | None:
        try:
            catalog = await asyncio.to_thread(self._process_catalog)
            for ref in catalog:
                if ref.id == process_id:
                    return ref.title
        except Exception:  # noqa: BLE001 — название темы не критично
            log.warning("Не удалось получить каталог процессов для темы", exc_info=True)
        return None

    async def _state_after_success(
        self,
        prev_state: AgentState,
        plan: SearchPlan,
        execution: ExecutionResult,
        selected: SelectedTopic | None,
        fallback_topic: CurrentTopic | None,
    ) -> AgentState:
        if selected is not None:
            return AgentState(
                current_topic=CurrentTopic(title=selected.title, process_id=selected.process_id)
            )
        if fallback_topic is not None:
            return AgentState(current_topic=fallback_topic)
        if plan.process_id is not None:
            title = None
            for process in execution.processes:
                if process.id == plan.process_id:
                    title = process.title
                    break
            title = title or await self._catalog_title(plan.process_id)
            if title:
                return AgentState(
                    current_topic=CurrentTopic(title=title, process_id=plan.process_id)
                )
        elif execution.processes:
            top = max(execution.processes, key=lambda p: (p.similarity or 0.0, -p.id))
            return AgentState(current_topic=CurrentTopic(title=top.title, process_id=top.id))
        return prev_state

    async def _gated_answer_stream(
        self,
        text: str,
        hist: Sequence[Message],
        plan: SearchPlan,
        execution: ExecutionResult,
    ) -> AsyncIterator[str]:
        """Поток ответа LLM №2 под общим семафором (освобождается при закрытии генератора)."""
        async with self._answer_gate:
            async for piece in stream_answer_text(
                text, hist, plan, execution, llm=self._llm
            ):
                yield piece

    async def _stream_answer_events(
        self,
        text: str,
        hist: Sequence[Message],
        plan: SearchPlan,
        execution: ExecutionResult,
        prev_state: AgentState,
        selected: SelectedTopic | None,
        fallback_topic: CurrentTopic | None,
        deadline: float | None,
        selected_step: SelectedStep | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        allowed_images = build_allowed_images(execution, self._settings)
        proc_ids = allowed_process_ids(execution)
        step_ids = allowed_step_ids(execution)
        emitted_partial = False
        last_error: Exception | None = None
        final_response: AgentResponse | None = None
        final_images: list[ImageAsset] = []

        for attempt in range(1, MAX_RESPONSE_ATTEMPTS + 1):
            parser = StreamingResponseParser()
            blocks: list[ContentBlock] = []
            images_meta: list[ImageAsset] = []
            used_images: set[int] = set()
            attempt_emitted = False
            attempt_status: str | None = None
            current_text_len = 0
            text_started = False
            aiter = None
            try:
                aiter = self._gated_answer_stream(
                    text, hist, plan, execution
                ).__aiter__()
                while True:
                    try:
                        async with asyncio.timeout_at(deadline):
                            piece = await aiter.__anext__()
                    except StopAsyncIteration:
                        break
                    for event in parser.feed(piece):
                        etype = event.get("type")
                        if etype == "status":
                            attempt_status = event.get("status")
                            if attempt_status not in ("success", "not_found", "clarification"):
                                raise AgentLLMError(f"неизвестный status ответа LLM: {attempt_status!r}")
                        elif etype == "text_start":
                            current_text_len = 0
                            text_started = True
                            if attempt_status == "success":
                                yield {"type": "text_start"}
                        elif etype == "text_delta":
                            delta = event.get("text") or ""
                            current_text_len += len(delta)
                            if current_text_len > MAX_TEXT_BLOCK_CHARS:
                                raise AgentLLMError(
                                    f"текстовый блок слишком длинный (>{MAX_TEXT_BLOCK_CHARS})"
                                )
                            if attempt_status == "success" and delta:
                                if delta.strip():
                                    emitted_partial = True
                                    attempt_emitted = True
                                yield {"type": "text_delta", "text": delta}
                        elif etype == "text_end":
                            block_text = (event.get("text") or "").strip()
                            if attempt_status == "success":
                                if not block_text:
                                    raise AgentLLMError("пустой текстовый блок")
                                if len(block_text) > MAX_TEXT_BLOCK_CHARS:
                                    raise AgentLLMError(
                                        f"текстовый блок слишком длинный (>{MAX_TEXT_BLOCK_CHARS})"
                                    )
                                yield {"type": "text_end", "text": block_text}
                                blocks.append(TextBlock(content=block_text))
                            elif text_started and block_text:
                                blocks.append(TextBlock(content=block_text))
                        elif etype == "image":
                            if attempt_status != "success":
                                continue
                            image_id = event.get("image_id")
                            info: ImageInfo | None = allowed_images.get(image_id)  # type: ignore[arg-type]
                            if info is None:
                                log.warning(
                                    "Ответ LLM: image_id=%s отсутствует в результатах поиска — пропускаю",
                                    image_id,
                                )
                                continue
                            if info.id in used_images:
                                log.warning("Ответ LLM: image_id=%s повторяется — пропускаю", info.id)
                                continue
                            if info.process_id not in proc_ids or info.step_id not in step_ids:
                                log.warning(
                                    "Ответ LLM: image_id=%s вне результатов текущего поиска — пропускаю",
                                    info.id,
                                )
                                continue
                            used_images.add(info.id)
                            blocks.append(ImageBlock(image_id=info.id))
                            meta = ImageAsset(
                                image_id=info.id, path=info.path, description=info.description
                            )
                            images_meta.append(meta)
                            emitted_partial = True
                            attempt_emitted = True
                            yield {
                                "type": "image",
                                "image_id": info.id,
                                "path": info.path,
                                "description": info.description,
                            }
                        elif etype == "block_error":
                            raise AgentLLMError(str(event.get("error") or "некорректный блок ответа"))
                parser.finalize()
                if parser.status not in ("success", "not_found", "clarification"):
                    raise AgentLLMError("LLM не вернула корректный status ответа")
                response = AgentResponse(
                    status=parser.status, content=blocks, options=parser.final_options()
                )  # type: ignore[arg-type]
                validated = validate_agent_response(
                    response,
                    allowed_images,
                    process_ids=proc_ids,
                    step_ids=step_ids,
                )
                final_response = validated
                final_images = images_meta
                break
            except AgentLLMError as exc:
                last_error = exc
                log.warning(
                    "Ответ LLM №2 не прошёл проверку (попытка %d из %d): %s",
                    attempt, MAX_RESPONSE_ATTEMPTS, exc,
                )
                if attempt_emitted:
                    # пользователю уже начали отправлять блоки — повтор дал бы дубль
                    emitted_partial = True
                    break
            finally:
                if aiter is not None:
                    try:
                        await aiter.aclose()
                    except Exception:  # noqa: BLE001 — закрытие генератора не должно менять исход ошибки
                        log.debug("Ошибка закрытия потокового генератора ответа", exc_info=True)

        new_state = await self._state_after_success(
            prev_state, plan, execution, selected, fallback_topic
        )
        if final_response is None:
            message = compose_not_found_message() if not emitted_partial else (
                "Не удалось сформировать ответ полностью. Попробуйте переформулировать вопрос."
            )
            yield {
                "type": "result",
                "result": _result_dict(
                    AgentResult(status="not_found", message=message, state=new_state)
                ),
            }
            return

        if final_response.status == "success":
            text_summary = "\n\n".join(
                block.content for block in final_response.content if isinstance(block, TextBlock)
            )
            follow_up_steps = await self._follow_up_steps(
                selected_step, plan, execution, fallback_topic
            )
            if follow_up_steps:
                follow_up = [step.title for step in follow_up_steps]
            else:
                follow_up = list(final_response.options)
                if not follow_up and _asks_clarification(final_response.content):
                    follow_up = _step_options(execution)
                if not follow_up and plan.depth == "overview":
                    overview_pid = plan.process_id or (
                        execution.processes[0].id if execution.processes else None
                    )
                    if overview_pid is not None:
                        follow_up = await asyncio.to_thread(
                            load_process_step_options, self._settings, overview_pid
                        )
            attachments: list[Attachment] = []
            if plan.attach_document:
                attachments = build_attachments(
                    execution,
                    max_image_steps=0,
                    max_source_files=self._agent_settings.max_source_files_in_answer,
                    settings=self._settings,
                )
            yield {
                "type": "result",
                "result": _result_dict(
                    AgentResult(
                        status="success",
                        message=text_summary or "Готово.",
                        content=final_response.content,
                        images=final_images,
                        attachments=[a for a in attachments if a.type == "file"],
                        follow_up_options=follow_up,
                        follow_up_steps=follow_up_steps,
                        state=new_state,
                    )
                ),
            }
            return

        if final_response.status == "not_found":
            summary = "\n\n".join(
                block.content for block in final_response.content if isinstance(block, TextBlock)
            ).strip()
            yield {
                "type": "result",
                "result": _result_dict(
                    AgentResult(
                        status="not_found",
                        message=summary or compose_not_found_message(),
                        content=final_response.content,
                        state=new_state,
                    )
                ),
            }
            return

        # status == clarification: уточняющий вопрос LLM №2 с кнопками-вариантами
        summary = "\n\n".join(
            block.content for block in final_response.content if isinstance(block, TextBlock)
        ).strip()
        follow_up = list(final_response.options)
        follow_up_steps: list[StepOption] = []
        if not follow_up:
            follow_up_steps = await self._follow_up_steps(
                selected_step, plan, execution, fallback_topic, exclude_current=False
            )
            if follow_up_steps:
                follow_up = [step.title for step in follow_up_steps]
            else:
                follow_up = _step_options(execution)
        yield {
            "type": "result",
            "result": _result_dict(
                AgentResult(
                    status="clarification",
                    message=summary or DEFAULT_CLARIFICATION,
                    follow_up_options=follow_up,
                    follow_up_steps=follow_up_steps,
                    state=prev_state,
                )
            ),
        }


_STEP_PREFIX_RE = re.compile(r"^\s*шаг\s*\d+\s*[\.\:\-]?\s*", re.IGNORECASE)


def _normalize_step_title(title: str) -> str:
    return _STEP_PREFIX_RE.sub("", (title or "").strip()).strip().casefold()


def _is_same_step(step: StepOption, current_order: int | None, current_title: str | None) -> bool:
    if current_order is not None and step.order_number is not None and step.order_number == current_order:
        return True
    if current_title and _normalize_step_title(step.title) == _normalize_step_title(current_title):
        return True
    return False


def _asks_clarification(content: Sequence[ContentBlock]) -> bool:
    """Заканчивается ли ответ вопросом/предложением уточнить (тогда добавим кнопки шагов)."""
    texts = [block.content.strip() for block in content if isinstance(block, TextBlock)]
    if not texts:
        return False
    tail = texts[-1].lower()
    return tail.endswith("?") or "уточните" in tail


def _step_options(execution: ExecutionResult, limit: int = 10) -> list[str]:
    """Запасные кнопки-варианты из шагов текущего результата (если LLM не указала варианты)."""
    if len(execution.steps) < 2:
        return []
    ordered = sorted(
        execution.steps,
        key=lambda step: (-(step.similarity or 0.0), step.process_id, step.order_number),
    )
    options: list[str] = []
    seen: set[str] = set()
    for step in ordered:
        title = (step.title or "").strip()
        if not title or title.lower() in seen or len(title) > 80:
            continue
        seen.add(title.lower())
        options.append(title)
        if len(options) >= limit:
            break
    return options if len(options) >= 2 else []


def _result_dict(result: AgentResult) -> dict[str, Any]:
    return result.to_dict()


def _history_for_trace(history: Sequence["Message | dict[str, Any]"] | None) -> list[dict[str, Any]]:
    if not history:
        return []
    result: list[dict[str, Any]] = []
    for item in history:
        if isinstance(item, Message):
            result.append(item.model_dump())
        elif isinstance(item, dict):
            result.append(dict(item))
        else:
            result.append({"content": str(item)})
    return result


def _state_for_trace(state: "AgentState | dict[str, Any] | None") -> dict[str, Any] | None:
    if state is None:
        return None
    if isinstance(state, AgentState):
        return state.to_dict()
    if isinstance(state, dict):
        return dict(state)
    return None
