from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def patch(rel: str, old: str, new: str, *, allow_substring: bool = False) -> None:
    path = ROOT / rel
    text = path.read_text(encoding="utf-8")
    text = text.replace("\r\n", "\n")
    old = old.replace("\r\n", "\n")
    new = new.replace("\r\n", "\n")
    if allow_substring and new in text:
        print("SKIP", rel)
        return
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"PATCH FAIL {rel}: expected 1 match, got {count}\n{old[:300]}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print("OK", rel)


# remove duplicated follow_up_steps field
patch(
    "agent/schemas.py",
    '''    # структурированные кнопки-шаги: процесс + номер шага + подпись
    follow_up_steps: list[StepOption] = Field(default_factory=list)
    # структурированные кнопки-шаги: процесс + номер шага + подпись
    follow_up_steps: list[StepOption] = Field(default_factory=list)
''',
    '''    # структурированные кнопки-шаги: процесс + номер шага + подпись
    follow_up_steps: list[StepOption] = Field(default_factory=list)
''',
)

# ---------- agent/api.py ----------
patch(
    "agent/api.py",
    '''import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
''',
    '''import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
''',
)
patch(
    "agent/api.py",
    '''from agent.agent import DocAgent, warmup
from agent.errors import AgentError
from agent.schemas import (
    AgentResult,
    AgentState,
    ClarificationContext,
    Message,
    SelectedStep,
    SelectedTopic,
)
''',
    '''from agent.agent import DocAgent, warmup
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
''',
)
patch(
    "agent/api.py",
    '''class ProcessRequest(BaseModel):
    """Запрос backend'а к агенту (история и state приходят снаружи)."""

    message: str = Field(min_length=1)
    history: list[Message] = Field(default_factory=list)
    state: AgentState | None = None
    selected_topic: SelectedTopic | None = None
    selected_step: SelectedStep | None = None
    clarification: ClarificationContext | None = None
''',
    '''class ProcessRequest(BaseModel):
    """Запрос backend'а к агенту (история и state приходят снаружи)."""

    message: str = ""
    request_id: str | None = None
    history: list[Message] = Field(default_factory=list)
    state: AgentState | None = None
    selected_topic: SelectedTopic | None = None
    selected_step: SelectedStep | None = None
    clarification: ClarificationContext | None = None
''',
)
patch(
    "agent/api.py",
    '''def build_app(agent: DocAgent | None = None, settings: Settings | None = None) -> FastAPI:
    """Собрать FastAPI-приложение агента (`agent` можно подменить в тестах)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app_settings = settings or Settings()
        setup_logging(app_settings.log_level)
        if agent is None:
            await asyncio.to_thread(_prepare, app_settings)
            app.state.agent = DocAgent(app_settings)
        else:
            app.state.agent = agent
        app.state.settings = app_settings
        log.info("Агент готов принимать запросы")
        try:
            yield
        finally:
            tracing.flush_tracing()
''',
    '''def build_app(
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
''',
)
patch(
    "agent/api.py",
    '''    @app.post("/process", response_model=AgentResult)
    async def process(request: ProcessRequest, x_api_key: str | None = Header(default=None)) -> AgentResult:
        _check_api_key(x_api_key)
        doc_agent: DocAgent = app.state.agent
        try:
            return await doc_agent.process_message(
                request.message,
                history=request.history,
                state=request.state,
                selected_topic=request.selected_topic,
                selected_step=request.selected_step,
                clarification=request.clarification,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except AgentError as exc:
            log.exception("Ошибка агента")
            raise HTTPException(status_code=502, detail=f"Ошибка агента: {exc}") from exc
        except RetrievalError as exc:
            log.exception("Ошибка поиска по базе знаний")
            raise HTTPException(status_code=503, detail=f"Ошибка поиска: {exc}") from exc
''',
    '''    def _resolve_request_id(raw: str | None) -> str:
        value = (raw or "").strip()
        return value or f"req_{uuid.uuid4().hex[:12]}"

    def _apply_routing(result: AgentResult, decision: RouterDecision, request_id: str) -> AgentResult:
        if result.metrics is None:
            result.metrics = AgentMetrics()
        result.routing = decision.routing(request_id)
        log_routing(result.routing)
        return result

    async def _route(message: str, state: AgentState | None) -> RouterDecision | None:
        app_router: MessageRouter | None = getattr(app.state, "router", None)
        if app_router is None:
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
            decision = await _route(request.message, request.state)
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
''',
)

patch(
    "agent/api.py",
    '''        async def event_stream() -> AsyncIterator[str]:
            try:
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
                        if event.get("type") == "result" and hasattr(event.get("result"), "model_dump"):
                            event = {**event, "result": event["result"].model_dump()}
                        yield json.dumps(event, ensure_ascii=False) + "\\n"
                else:
                    result: AgentResult = await doc_agent.process_message(
                        request.message,
                        history=request.history,
                        state=request.state,
                        selected_topic=request.selected_topic,
                        selected_step=request.selected_step,
                        clarification=request.clarification,
                    )
                    yield json.dumps({"type": "result", "result": result.model_dump()}, ensure_ascii=False) + "\\n"
            except ValueError as exc:
''',
    '''        request_id = _resolve_request_id(request.request_id)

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
                decision = await _route(request.message, request.state)
                if decision is not None and decision.result is not None:
                    result = _apply_routing(decision.result, decision, request_id)
                    for event in _result_events(result):
                        yield json.dumps(event, ensure_ascii=False) + "\\n"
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
                        yield json.dumps(event, ensure_ascii=False) + "\\n"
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
                    yield json.dumps({"type": "result", "result": result.model_dump()}, ensure_ascii=False) + "\\n"
            except ValueError as exc:
''',
)

print("DONE")
