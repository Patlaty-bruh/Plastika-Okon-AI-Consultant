"""HTTP-интерфейс RAG-агента: `POST /process`, `POST /process/stream`, `GET /health`.

Сервис не хранит историю и состояние диалога: backend передаёт их в каждом запросе
и получает обновлённое состояние обратно. Логики Telegram здесь нет.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator

from agent import tracing
from agent.agent import DocAgent, warmup
from agent.errors import AgentError
from agent.faq import FAQ_UNAVAILABLE_MESSAGE, FAQService
from agent.router import MessageRouter, RouterDecision, log_routing
from agent.schemas import (
    AgentMetrics,
    AgentResult,
    AgentState,
    ClarificationContext,
    FaqPage,
    ImageBlock,
    Message,
    RoutingInfo,
    SelectedStep,
    SelectedTopic,
    TextBlock,
)
from rag1c.config import Settings
from rag1c.db import close_database_pool, open_database_pool
from rag1c.retrieval import RetrievalError
from rag1c.store import KnowledgeStore

log = logging.getLogger("agent.api")

NOISY_LOGGERS = (
    "httpx", "httpx2", "httpcore", "urllib3", "huggingface_hub",
    "sentence_transformers", "transformers", "filelock",
)


class ProcessRequest(BaseModel):
    """Запрос backend'а к агенту (история и state приходят снаружи)."""

    message: str = Field(default="", max_length=2000)
    request_id: str | None = Field(default=None, max_length=64)
    history: list[Message] = Field(default_factory=list, max_length=20)
    state: AgentState | None = None
    selected_topic: SelectedTopic | None = None
    selected_step: SelectedStep | None = None
    clarification: ClarificationContext | None = None
    faq_id: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _check_sizes(self) -> "ProcessRequest":
        total = 0
        for item in self.history:
            if len(item.content) > 4000:
                raise ValueError("Слишком длинное сообщение в истории")
            total += len(item.content)
        if total > 20000:
            raise ValueError("Слишком большой объём истории")
        if self.state is not None and len(self.state.model_dump_json()) > 32768:
            raise ValueError("Слишком большое состояние диалога")
        if self.selected_topic is not None and len(self.selected_topic.title) > 200:
            raise ValueError("Слишком длинное название темы")
        if self.selected_step is not None and len(self.selected_step.title) > 200:
            raise ValueError("Слишком длинное название шага")
        if self.clarification is not None:
            if len(self.clarification.original_message) > 2000:
                raise ValueError("Слишком длинный исходный вопрос")
            if len(self.clarification.clarification_message or "") > 2000:
                raise ValueError("Слишком длинное уточнение")
            if len(self.clarification.topic_options) > 10:
                raise ValueError("Слишком много вариантов уточнения")
            if len(self.clarification.model_dump_json()) > 20000:
                raise ValueError("Слишком большой контекст уточнения")
        return self


class FaqPageRequest(BaseModel):
    """Запрос следующей страницы кнопок шагов для готового ответа FAQ."""

    process_id: int = Field(ge=1)
    page: int = Field(default=0, ge=0, le=100000)
    exclude_step_id: int | None = Field(default=None, ge=1)


class FaqStepRequest(BaseModel):
    """Запрос метаданных шага, выбранного кнопкой готового ответа FAQ."""

    step_id: int = Field(ge=1)


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # transformers/sentence-transformers и httpx сыплют предупреждениями — оставляем ошибки
    for noisy in NOISY_LOGGERS:
        logging.getLogger(noisy).setLevel(logging.ERROR)


def wait_for_database(settings: Settings, *, timeout: float = 60.0, interval: float = 2.0) -> None:
    """Дождаться готовности PostgreSQL (depends_on + healthcheck — не единственная гарантия)."""
    import psycopg

    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(**settings.conninfo_kwargs) as conn:
                conn.execute("SELECT 1")
            log.info("База знаний доступна: %s:%s/%s", settings.postgres_host,
                     settings.postgres_port, settings.postgres_db)
            return
        except psycopg.Error as exc:
            last_error = exc
            log.info("БД ещё не готова (%s) — повтор через %.0f с", type(exc).__name__, interval)
            time.sleep(interval)
    raise RuntimeError(f"База знаний недоступна за {timeout:.0f} с: {last_error}")


def build_app(
    agent: DocAgent | None = None,
    settings: Settings | None = None,
    router: MessageRouter | None = None,
    step_resolver: Any | None = None,
) -> FastAPI:
    """Собрать FastAPI-приложение агента (`agent`/`router` можно подменить в тестах)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app_settings = settings or Settings()
        setup_logging(app_settings.log_level)
        app_router = router
        owns_agent = agent is None
        if agent is None:
            await asyncio.to_thread(_prepare, app_settings)
            app.state.agent = DocAgent(app_settings)
            if app_router is None:
                app_router = MessageRouter(app_settings)
        else:
            app.state.agent = agent
        app.state.settings = app_settings
        app.state.router = app_router
        app.state.step_resolver = step_resolver
        log.info("Агент готов принимать запросы")
        try:
            yield
        finally:
            if owns_agent:
                await asyncio.to_thread(close_database_pool)
            tracing.flush_tracing()

    app = FastAPI(
        title="RAG-агент по документации 1С:ERP",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def _check_api_key(x_api_key: str | None) -> None:
        expected = getattr(app.state.settings, "admin_api_key_value", None)
        if not expected:
            log.error("AGENT_ADMIN_API_KEY не задан — запрос к API агента отклонён")
            raise HTTPException(status_code=503, detail="API агента не настроен")
        provided = (x_api_key or "").encode("utf-8")
        if not secrets.compare_digest(provided, expected.encode("utf-8")):
            raise HTTPException(status_code=401, detail="Неверный или отсутствующий API Key")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    def _resolve_request_id(raw: str | None) -> str:
        value = (raw or "").strip()
        return value or f"req_{uuid.uuid4().hex[:12]}"

    def _apply_routing(result: AgentResult, decision: RouterDecision, request_id: str) -> AgentResult:
        if result.metrics is None:
            result.metrics = AgentMetrics()
        result.routing = decision.routing(request_id)
        log_routing(result.routing)
        return result

    def _faq_service() -> FAQService | None:
        app_router: MessageRouter | None = getattr(app.state, "router", None)
        service = getattr(app_router, "_faq", None) if app_router is not None else None
        return service if isinstance(service, FAQService) else service

    def _open_faq_result(faq_id: int, request_id: str) -> AgentResult:
        service = _faq_service()
        if service is None:
            result = AgentResult(
                status="not_found",
                message=FAQ_UNAVAILABLE_MESSAGE,
                metrics=AgentMetrics(),
            )
        else:
            try:
                result = service.open(faq_id)
            except Exception:  # noqa: BLE001 — ошибка FAQ не должна ломать открытие кнопки
                log.exception("FAQ: не удалось открыть запись %s", faq_id)
                result = AgentResult(
                    status="not_found",
                    message=FAQ_UNAVAILABLE_MESSAGE,
                    metrics=AgentMetrics(),
                )
        if result.metrics is None:
            result.metrics = AgentMetrics()
        result.routing = RoutingInfo(
            request_id=request_id,
            reason="faq",
            validation_result="",
            faq_id=faq_id,
            similarity=None,
            agent_called=False,
            timings={},
        )
        log_routing(result.routing)
        return result

    async def _route(
        message: str,
        state: AgentState | None,
        *,
        selected_step: SelectedStep | None = None,
    ) -> RouterDecision | None:
        app_router: MessageRouter | None = getattr(app.state, "router", None)
        if app_router is None:
            return None
        # Выбранный кнопкой шаг сразу уходит в Agent: план по нему строится без LLM №1 и FAQ.
        if selected_step is not None:
            return None
        return await app_router.route(message, state=state)

    @app.post("/process", response_model=AgentResult)
    async def process(request: ProcessRequest, x_api_key: str | None = Header(default=None)) -> AgentResult:
        _check_api_key(x_api_key)
        doc_agent: DocAgent = app.state.agent
        if (
            not request.message.strip()
            and request.faq_id is None
            and getattr(app.state, "router", None) is None
        ):
            raise HTTPException(status_code=422, detail="Сообщение не должно быть пустым")
        request_id = _resolve_request_id(request.request_id)
        try:
            if request.faq_id is not None:
                return await asyncio.to_thread(_open_faq_result, request.faq_id, request_id)
            decision = await _route(
                request.message, request.state, selected_step=request.selected_step
            )
            if decision is not None and decision.result is not None:
                return _apply_routing(decision.result, decision, request_id)
            result = await doc_agent.process_message(
                request.message,
                history=request.history,
                state=request.state,
                selected_topic=request.selected_topic,
                selected_step=request.selected_step,
                clarification=request.clarification,
            )
            if decision is not None:
                result = _apply_routing(result, decision, request_id)
            return result
        except ValueError:
            log.info("Некорректный запрос request_id=%s", request_id)
            raise HTTPException(status_code=422, detail="Некорректный запрос") from None
        except AgentError:
            log.exception("Ошибка агента request_id=%s", request_id)
            raise HTTPException(status_code=502, detail="Ошибка обработки запроса") from None
        except RetrievalError:
            log.exception("Ошибка поиска по базе знаний request_id=%s", request_id)
            raise HTTPException(status_code=503, detail="Сервис временно недоступен") from None
        except Exception:
            log.exception("Внутренняя ошибка агента request_id=%s", request_id)
            raise HTTPException(status_code=500, detail="Внутренняя ошибка") from None

    @app.post("/process/stream")
    async def process_stream(
        request: ProcessRequest, x_api_key: str | None = Header(default=None)
    ) -> StreamingResponse:
        _check_api_key(x_api_key)
        doc_agent: DocAgent = app.state.agent

        request_id = _resolve_request_id(request.request_id)

        def _result_events(result: AgentResult) -> list[dict]:
            events: list[dict] = []
            has_text = False
            if result.faq_note:
                events.append({"type": "note", "text": result.faq_note})
            for block in result.content:
                if isinstance(block, TextBlock):
                    has_text = True
                    text = block.content
                    events.append({"type": "text_start"})
                    events.append({"type": "text_delta", "text": text})
                    events.append({"type": "text_end", "text": text})
                elif isinstance(block, ImageBlock):
                    asset = next(
                        (img for img in result.images if img.image_id == block.image_id), None
                    )
                    if asset is not None:
                        events.append({
                            "type": "image",
                            "image_id": asset.image_id,
                            "path": asset.path,
                            "description": asset.description,
                        })
            if not has_text and result.message.strip():
                text = result.message
                events.append({"type": "text_start"})
                events.append({"type": "text_delta", "text": text})
                events.append({"type": "text_end", "text": text})
            events.append({"type": "result", "result": result.model_dump()})
            return events

        def _event_result(event: dict) -> AgentResult | None:
            payload = event.get("result")
            if isinstance(payload, AgentResult):
                return payload
            if isinstance(payload, dict):
                try:
                    return AgentResult.model_validate(payload)
                except Exception:  # noqa: BLE001
                    return None
            return None

        async def event_stream() -> AsyncIterator[str]:
            try:
                if request.faq_id is not None:
                    faq_result = await asyncio.to_thread(
                        _open_faq_result, request.faq_id, request_id
                    )
                    for event in _result_events(faq_result):
                        yield json.dumps(event, ensure_ascii=False) + "\n"
                    return
                decision = await _route(
                    request.message, request.state, selected_step=request.selected_step
                )
                if decision is not None and decision.result is not None:
                    result = _apply_routing(decision.result, decision, request_id)
                    for event in _result_events(result):
                        yield json.dumps(event, ensure_ascii=False) + "\n"
                    return
                streamer = getattr(doc_agent, "process_message_stream", None)
                if streamer is not None:
                    async for event in streamer(
                        request.message,
                        history=request.history,
                        state=request.state,
                        selected_topic=request.selected_topic,
                        selected_step=request.selected_step,
                        clarification=request.clarification,
                    ):
                        if event.get("type") == "result":
                            result = _event_result(event)
                            if result is not None:
                                if decision is not None:
                                    _apply_routing(result, decision, request_id)
                                event = {**event, "result": result.model_dump()}
                            elif hasattr(event.get("result"), "model_dump"):
                                event = {**event, "result": event["result"].model_dump()}
                        yield json.dumps(event, ensure_ascii=False) + "\n"
                else:
                    result = await doc_agent.process_message(
                        request.message,
                        history=request.history,
                        state=request.state,
                        selected_topic=request.selected_topic,
                        selected_step=request.selected_step,
                        clarification=request.clarification,
                    )
                    if decision is not None:
                        result = _apply_routing(result, decision, request_id)
                    yield json.dumps({"type": "result", "result": result.model_dump()}, ensure_ascii=False) + "\n"
            except ValueError:
                log.info("Некорректный потоковый запрос request_id=%s", request_id)
                yield json.dumps(
                    {"type": "error", "code": 422, "message": "Некорректный запрос", "request_id": request_id},
                    ensure_ascii=False,
                ) + "\n"
            except RetrievalError:
                log.exception("Ошибка поиска по базе знаний request_id=%s", request_id)
                yield json.dumps(
                    {"type": "error", "code": 503, "message": "Сервис временно недоступен", "request_id": request_id},
                    ensure_ascii=False,
                ) + "\n"
            except AgentError:
                log.exception("Ошибка агента request_id=%s", request_id)
                yield json.dumps(
                    {"type": "error", "code": 502, "message": "Ошибка обработки запроса", "request_id": request_id},
                    ensure_ascii=False,
                ) + "\n"
            except Exception:  # noqa: BLE001
                log.exception("Необработанная ошибка агента request_id=%s", request_id)
                yield json.dumps(
                    {"type": "error", "code": 500, "message": "Внутренняя ошибка", "request_id": request_id},
                    ensure_ascii=False,
                ) + "\n"

        return StreamingResponse(
            event_stream(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    def _resolve_faq_step(step_id: int) -> SelectedStep:
        with KnowledgeStore(app.state.settings) as store:
            rows = store.get_steps_by_ids([int(step_id)])
        if not rows:
            raise KeyError(step_id)
        step = rows[0]
        title = str(step.get("title") or "").strip()
        order_number = step.get("order_number")
        if not title:
            title = (
                f"Шаг {order_number}" if order_number is not None else f"Шаг #{step_id}"
            )
        return SelectedStep(
            process_id=int(step["process_id"]),
            order_number=int(order_number) if order_number is not None else None,
            title=title,
        )

    @app.post("/faq/step", response_model=SelectedStep)
    async def faq_step(
        request: FaqStepRequest, x_api_key: str | None = Header(default=None)
    ) -> SelectedStep:
        """Вернуть метаданные шага для кнопки FAQ: далее шаг обрабатывает LLM-агент."""
        _check_api_key(x_api_key)
        resolver = getattr(app.state, "step_resolver", None) or _resolve_faq_step
        try:
            return await asyncio.to_thread(resolver, int(request.step_id))
        except (KeyError, ValueError):
            raise HTTPException(status_code=404, detail="Шаг не найден") from None
        except Exception:
            log.exception("Ошибка получения шага FAQ id=%s", request.step_id)
            raise HTTPException(status_code=503, detail="Сервис временно недоступен") from None

    @app.post("/faq/page", response_model=FaqPage)
    async def faq_page(
        request: FaqPageRequest, x_api_key: str | None = Header(default=None)
    ) -> FaqPage:
        """Страница кнопок шагов процесса для перелистывания готового ответа FAQ."""
        _check_api_key(x_api_key)
        empty = FaqPage(
            process_id=request.process_id,
            page=0,
            pages=0,
            buttons=[],
            exclude_step_id=request.exclude_step_id,
        )
        agent_method = getattr(app.state.agent, "faq_page", None)
        if callable(agent_method):
            if request.exclude_step_id is not None:
                return await agent_method(
                    request.process_id, request.page, request.exclude_step_id
                )
            return await agent_method(request.process_id, request.page)
        service = _faq_service()
        if service is None or not getattr(app.state.settings, "faq_enabled", True):
            return empty
        try:
            return await asyncio.to_thread(
                service.page, request.process_id, request.page, request.exclude_step_id
            )
        except (KeyError, ValueError):
            return empty
        except Exception:  # noqa: BLE001
            log.exception("Ошибка получения страницы FAQ")
            raise HTTPException(status_code=503, detail="Сервис временно недоступен") from None

    return app


def _prepare(settings: Settings) -> None:
    """Дождаться БД, открыть пул соединений и прогреть модель эмбеддингов."""
    wait_for_database(settings)
    open_database_pool(settings)
    warmup(settings)


app = build_app()
