"""FastAPI-приложение Backend админ-панели."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.client import BotBackendClient
from app.config import AdminSettings
from app.routes import build_router, setup_logging


def create_app(settings: AdminSettings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app_settings = settings or AdminSettings()
        setup_logging(app_settings.log_level)
        client = BotBackendClient(app_settings)
        app.state.settings = app_settings
        app.state.client = client
        log = logging.getLogger("admin.backend")
        log.info("Backend админ-панели запущен. Backend бота: %s", app_settings.bot_backend_url)
        if not app_settings.bot_api_key:
            log.warning("BOT_BACKEND_API_KEY не задан — административный API бота отклонит запросы")
        try:
            yield
        finally:
            await client.aclose()

    app = FastAPI(
        title="Backend админ-панели RAG-бота",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=(settings or AdminSettings()).origins,
        allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(build_router())
    return app


app = create_app()
