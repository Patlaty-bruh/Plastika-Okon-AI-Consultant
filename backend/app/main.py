"""FastAPI-приложение Backend-сервиса: Telegram Long Polling → очередь → RAG-агент → ответы."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from backend.app.api.admin import build_admin_router
from backend.app.api.routes import build_router
from backend.app.config import BackendSettings
from backend.app.database.admin_store import AdminStore
from backend.app.database.dialog import DialogStore, wait_for_database
from backend.app.database.pool import DatabasePool
from backend.app.services.admin_service import AdminService
from backend.app.services.agent_client import AgentClient
from backend.app.services.dispatcher import UpdateDispatcher
from backend.app.services.polling import TelegramPoller
from backend.app.services.telegram import TelegramClient
from backend.app.services.worker import MessageWorker

log = logging.getLogger("backend.main")

NOISY_LOGGERS = ("httpx", "httpcore", "urllib3")


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    for noisy in NOISY_LOGGERS:
        logging.getLogger(noisy).setLevel(logging.WARNING)


def create_app(
    settings: BackendSettings | None = None,
    *,
    store: DialogStore | None = None,
    telegram: TelegramClient | None = None,
    agent: AgentClient | None = None,
    admin_store: AdminStore | None = None,
) -> FastAPI:
    """Собрать приложение; зависимости можно подменить в тестах."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app_settings = settings or BackendSettings()
        setup_logging(app_settings.log_level)
        if not app_settings.webhook_secret:
            log.warning(
                "TELEGRAM_WEBHOOK_SECRET не задан: POST /webhook будет возвращать 503 "
                "и не принимать обновления"
            )
        pool: DatabasePool | None = None
        db = store
        if db is None:
            await asyncio.to_thread(wait_for_database, app_settings)
            pool = DatabasePool(app_settings)
            await asyncio.to_thread(pool.open)
            db = DialogStore(app_settings, pool=pool)
        init_schema = getattr(db, "init_schema", None)
        if callable(init_schema):
            await asyncio.to_thread(init_schema)
        admin_db = admin_store
        if admin_db is None and store is None:
            admin_db = AdminStore(app_settings, pool=pool)
        if admin_db is not None:
            await asyncio.to_thread(admin_db.init_schema)
            added = await asyncio.to_thread(
                admin_db.sync_env_users, sorted(app_settings.allowed_chat_ids)
            )
            if added:
                log.info("В таблицу пользователей добавлено из ALLOWED_CHAT_ID: %d", added)
        tg = telegram or TelegramClient(app_settings)
        ag = agent or AgentClient(app_settings)
        worker = MessageWorker(app_settings, agent=ag, telegram=tg, store=db, admin_store=admin_db)
        # Poller нужен и при webhook-режиме: его process_envelope() вызывается
        # диспетчером; фоновый getUpdates запускаем только при long polling.
        poller = TelegramPoller(
            app_settings, telegram=tg, store=db, worker=worker, admin_store=admin_db
        )
        dispatcher = UpdateDispatcher(
            app_settings, poller.process_envelope, admin_store=admin_db
        )
        poller.set_submit(dispatcher.submit)
        dispatcher.start()
        if app_settings.telegram_polling_enabled:
            poller.start()
        admin_service = AdminService(
            app_settings, admin_store=admin_db, worker=dispatcher, agent_client=ag
        )

        app.state.settings = app_settings
        app.state.store = db
        app.state.admin_store = admin_db
        app.state.worker = worker
        app.state.poller = poller
        app.state.dispatcher = dispatcher
        app.state.admin_service = admin_service
        log.info(
            "Backend запущен: long polling=%s, приём webhook=%s, очередь maxsize=%d, "
            "чатов параллельно=%d, разрешённые chat_id: %s, административный API: %s",
            app_settings.telegram_polling_enabled,
            "включён" if app_settings.webhook_secret else "выключен (нет TELEGRAM_WEBHOOK_SECRET)",
            app_settings.queue_maxsize,
            app_settings.max_concurrent_chats,
            sorted(app_settings.allowed_chat_ids) or "—",
            "включён" if app_settings.admin_key else "ВЫКЛЮЧЕН (нет ADMIN_API_KEY)",
        )
        try:
            yield
        finally:
            # Запрещаем приём новых update, останавливаем polling, затем дожидаемся
            # текущих обработчиков (в пределах shutdown_grace_seconds) и закрываем клиентов/пул.
            dispatcher.begin_shutdown()
            if poller is not None:
                await poller.stop()
            await dispatcher.stop(grace_seconds=app_settings.shutdown_grace_seconds)
            for client in (ag, tg):
                close = getattr(client, "aclose", None)
                if callable(close):
                    await close()
            if pool is not None:
                await asyncio.to_thread(pool.close)

    app = FastAPI(
        title="Telegram backend для RAG-агента по документации 1С",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.include_router(build_router())
    app.include_router(build_admin_router())
    return app


app = create_app()
