"""HTTP-интерфейс RAG-агента: `POST /process`, `POST /process/stream`, `GET /health`.

Сервис не хранит историю и состояние диалога: backend передаёт их в каждом запросе
и получает обновлённое состояние обратно. Логики Telegram здесь нет.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from agent import tracing
from agent.agent import DocAgent, warmup
from agent.errors import AgentError
from agent.router import MessageRouter, RouterDecision, log_routing
from agent.schemas import (
    AgentMetrics,
    AgentResult,
    AgentState,
    ClarificationContext,
    ImageBlock,
    Message,
    RoutingInfo,
    SelectedStep,
    SelectedTopic,
    TextBlock,
)
from rag1c.config import Settings
from rag1c.retrieval import RetrievalError

log = logging.getLogger("agent.api")

NOISY_LOGGERS = (
    "httpx", "httpx2", "httpcore", "urllib3", "huggingface_hub",
    "sentence_transformers", "transformers", "filelock",
)


class ProcessRequest(BaseModel):
    """Запрос backend'а к агенту (история и state приходят снаружи)."""

    message: str = ""
    request_id: str | None = None
    history: list[Message] = Field(default_factory=list)
    state: AgentState | None = None
    selected_topic: SelectedTopic | None = None
    selected_step: SelectedStep | None = None
    clarification: ClarificationContext | None = None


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
) -> FastAPI:
    """Собрать FastAPI-приложение агента (`agent`/`router` можно подменить в тестах)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app_settings = settings or Settings()
        setup_logging(app_settings.log_level)
        app_router = router
        if agent is None:
            await asyncio.to_thread(_prepare, app_settings)
            app.state.agent = DocAgent(app_settings)
            if app_router is None:
                app_router = MessageRouter(app_settings)
        else:
            app.state.agent = agent
        app.state.settings = app_settings
        app.state.router = app_router
        log.info("Агент готов принимать запросы")
        try:
            yield
        finally:
            tracing.flush_tracing()

    app = FastAPI(title="RAG-агент по документации 1С:ERP", lifespan=lifespan)

    def _check_api_key(x_api_key: str | None) -> None:
        expected = getattr(app.state.settings, "admin_api_key_value", None)
        if expected and x_api_key != expected:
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
        if not request.message.strip() and getattr(app.state, "router", None) is None:
            raise HTTPException(status_code=422, detail="Сообщение не должно быть пустым")
        request_id = _resolve_request_id(request.request_id)
        try:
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
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except AgentError as exc:
            log.exception("Ошибка агента")
            raise HTTPException(status_code=502, detail=f"Ошибка агента: {exc}") from exc
        except RetrievalError as exc:
            log.exception("Ошибка поиска по базе знаний")
            raise HTTPException(status_code=503, detail=f"Ошибка поиска: {exc}") from exc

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
            except ValueError as exc:
                yield json.dumps(
                    {"type": "error", "code": 422, "message": str(exc)}, ensure_ascii=False
                ) + "\n"
            except RetrievalError as exc:
                log.exception("Ошибка поиска по базе знаний")
                yield json.dumps(
                    {"type": "error", "code": 503, "message": f"Ошибка поиска: {exc}"},
                    ensure_ascii=False,
                ) + "\n"
            except AgentError as exc:
                log.exception("Ошибка агента")
                yield json.dumps(
                    {"type": "error", "code": 502, "message": f"Ошибка агента: {exc}"},
                    ensure_ascii=False,
                ) + "\n"
            except Exception as exc:  # noqa: BLE001
                log.exception("Необработанная ошибка агента")
                yield json.dumps(
                    {"type": "error", "code": 500, "message": f"Внутренняя ошибка агента: {exc}"},
                    ensure_ascii=False,
                ) + "\n"

        return StreamingResponse(
            event_stream(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


def _prepare(settings: Settings) -> None:
    """Дождаться БД и прогреть модель эмбеддингов до старта приёма запросов."""
    wait_for_database(settings)
    warmup(settings)


app = build_app()
