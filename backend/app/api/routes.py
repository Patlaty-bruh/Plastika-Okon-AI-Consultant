"""HTTP-эндпоинты backend'а: healthcheck и приём Telegram Webhook."""

from __future__ import annotations

import logging
import secrets
from typing import Any

from fastapi import APIRouter, HTTPException, Request

log = logging.getLogger("backend.webhook")
WEBHOOK_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @router.post("/webhook")
    async def telegram_webhook(request: Request) -> dict[str, bool]:
        """Принять Telegram Update: проверить секрет, JSON и передать в очередь обработки.

        Обновление обрабатывается тем же TelegramPoller.handle_update, что и при Long Polling:
        фильтр доступа → dedup по update_id → очередь → MessageWorker → RAG-агент.
        """
        settings = getattr(request.app.state, "settings", None)
        expected = settings.webhook_secret if settings is not None else None
        if not expected:
            log.error("TELEGRAM_WEBHOOK_SECRET не задан — POST /webhook отклонён")
            raise HTTPException(
                status_code=503,
                detail="Webhook не настроен: отсутствует TELEGRAM_WEBHOOK_SECRET",
            )

        provided = request.headers.get(WEBHOOK_SECRET_HEADER)
        if not provided or not secrets.compare_digest(
            provided.encode("utf-8"), expected.encode("utf-8")
        ):
            log.warning("Telegram webhook отклонён: отсутствует или неверный секретный заголовок")
            raise HTTPException(status_code=403, detail="Forbidden")

        try:
            payload: Any = await request.json()
        except (ValueError, UnicodeDecodeError):
            log.warning("Telegram webhook: тело запроса не является корректным JSON")
            raise HTTPException(status_code=400, detail="Некорректный JSON")

        update_id = payload.get("update_id") if isinstance(payload, dict) else None
        if isinstance(update_id, int) and not isinstance(update_id, bool):
            log.info("Telegram webhook: принято обновление update_id=%s", update_id)
        else:
            log.info("Telegram webhook: принято обновление без update_id")
        poller = getattr(request.app.state, "poller", None)
        handler = getattr(poller, "handle_update", None)
        if not isinstance(payload, dict):
            log.warning("Telegram webhook: тело не является объектом обновления — пропуск")
            return {"ok": True}
        if callable(handler):
            try:
                await handler(payload)
            except Exception:
                log.exception(
                    "Telegram webhook: ошибка обработки update_id=%s", update_id
                )
                raise HTTPException(status_code=500, detail="Ошибка обработки обновления")
        return {"ok": True}

    return router
