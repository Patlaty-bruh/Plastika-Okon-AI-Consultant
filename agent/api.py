"""HTTP-интерфейс RAG-агента: `POST /process`, `GET /health`.

Сервис не хранит историю и состояние диалога: backend передаёт их в каждом запросе
и получает обновлённое состояние обратно. Логики Telegram здесь нет.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from agent import tracing
from agent.agent import DocAgent, warmup
from agent.errors import AgentError
from agent.schemas import AgentResult, AgentState, Message
from rag1c.config import Settings
from rag1c.retrieval import RetrievalError

log = logging.getLogger("agent.api")

NOISY_LOGGERS = (
    "httpx", "httpx2", "httpcore", "urllib3", "huggingface_hub",
    "sentence_transformers", "transformers", "filelock",
)


class ProcessRequest(BaseModel):
    """Запрос backend'а к агенту (история и state приходят снаружи)."""

    message: str = Field(min_length=1)
    history: list[Message] = Field(default_factory=list)
    state: AgentState | None = None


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


def build_app(agent: DocAgent | None = None, settings: Settings | None = None) -> FastAPI:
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

    app = FastAPI(title="RAG-агент по документации 1С:ERP", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/process", response_model=AgentResult)
    async def process(request: ProcessRequest, x_api_key: str | None = Header(default=None)) -> AgentResult:
        expected = getattr(app.state.settings, "admin_api_key_value", None)
        if expected and x_api_key != expected:
            raise HTTPException(status_code=401, detail="Неверный или отсутствующий API Key")
        doc_agent: DocAgent = app.state.agent
        try:
            return await doc_agent.process_message(
                request.message, history=request.history, state=request.state
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except AgentError as exc:
            log.exception("Ошибка агента")
            raise HTTPException(status_code=502, detail=f"Ошибка агента: {exc}") from exc
        except RetrievalError as exc:
            log.exception("Ошибка поиска по базе знаний")
            raise HTTPException(status_code=503, detail=f"Ошибка поиска: {exc}") from exc

    return app


def _prepare(settings: Settings) -> None:
    """Дождаться БД и прогреть модель эмбеддингов до старта приёма запросов."""
    wait_for_database(settings)
    warmup(settings)


app = build_app()
