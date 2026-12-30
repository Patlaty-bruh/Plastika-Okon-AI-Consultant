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
        """Принять Telegram Update: секрет, JSON, dedup и быстрая постановка в очередь.

        В самом запросе нет БД, Telegram API и агента: UpdateDispatcher.submit извлекает
        update_id/chat_id, проверяет дубликат в памяти и кладёт обновление в ограниченную
        очередь. При переполнении возвращается 503, чтобы Telegram повторил доставку.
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

        if not isinstance(payload, dict):
            log.warning("Telegram webhook: тело не является объектом обновления — пропуск")
            return {"ok": True}
        update_id = payload.get("update_id")
        dispatcher = getattr(request.app.state, "dispatcher", None)
        if dispatcher is None:
            log.error("Telegram webhook: диспетчер обновлений не запущен — запрос отклонён")
            raise HTTPException(status_code=503, detail="Сервис не готов принимать обновления")
        try:
            result = await dispatcher.submit(payload)
        except Exception:
            log.exception("Telegram webhook: ошибка постановки update_id=%s", update_id)
            raise HTTPException(status_code=500, detail="Ошибка обработки обновления")
        status = result.status
        if status == "accepted":
            log.info("Telegram webhook: принято обновление update_id=%s", update_id)
            return {"ok": True}
        if status == "duplicate":
            log.info("Telegram webhook: дубль update_id=%s проигнорирован", update_id)
            return {"ok": True}
        if status == "invalid":
            log.info("Telegram webhook: обновление без update_id/chat_id проигнорировано")
            return {"ok": True}
        if status == "overflow":
            log.warning("Telegram webhook: очередь переполнена, update_id=%s", update_id)
            raise HTTPException(
                status_code=503, detail="Очередь переполнена", headers={"Retry-After": "1"}
            )
        if status == "shutting_down":
            log.warning("Telegram webhook: сервис останавливается, update_id=%s", update_id)
            raise HTTPException(
                status_code=503, detail="Сервис останавливается", headers={"Retry-After": "1"}
            )
        log.warning("Telegram webhook: неизвестный результат приёма %s", status)
        return {"ok": True}

    return router
