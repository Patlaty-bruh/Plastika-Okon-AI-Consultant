"""HTTP-эндпоинты backend'а: приём Telegram webhook и healthcheck."""

from __future__ import annotations

import asyncio
import logging
import secrets

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from backend.app.services.worker import IncomingMessage

log = logging.getLogger(__name__)


def build_router() -> APIRouter:
    """Роутер читает зависимости из `request.app.state` (worker, store, settings)."""
    router = APIRouter()

    @router.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @router.post("/telegram/webhook")
    async def telegram_webhook(request: Request) -> Response:
        app = request.app
        settings = app.state.settings
        worker = app.state.worker
        store = app.state.store
        ok = JSONResponse({"ok": True})

        # 1. Секрет webhook: Telegram присылает его в заголовке X-Telegram-Bot-Api-Secret-Token
        expected = settings.webhook_secret
        received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not expected or not secrets.compare_digest(received, expected):
            log.warning("Webhook отклонён: неверный секрет запроса")
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)

        # 2. Разбор обновления
        try:
            update = await request.json()
        except Exception:  # noqa: BLE001 — некорректный JSON
            return JSONResponse({"ok": False, "error": "invalid json"}, status_code=400)
        if not isinstance(update, dict):
            return JSONResponse({"ok": False, "error": "invalid update"}, status_code=400)

        update_id = update.get("update_id")
        message = update.get("message") if isinstance(update.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = chat.get("id")
        text = (message.get("text") or "").strip() if isinstance(message.get("text"), str) else ""

        if not isinstance(update_id, int) or not isinstance(chat_id, int):
            log.warning("Webhook: обновление без update_id/message.chat.id пропущено")
            return ok

        # 3. Только разрешённый chat_id (тестовый пользователь)
        allowed = settings.allowed_chat_ids
        if chat_id not in allowed:
            log.warning("Webhook отклонён: chat_id=%s отсутствует в ALLOWED_CHAT_ID", chat_id)
            return ok

        if not text:
            log.info("Webhook: не-текстовое сообщение (update_id=%s) пропущено", update_id)
            return ok

        # 4. Защита от повторной обработки одного Telegram Update
        is_new = await asyncio.to_thread(store.register_update, update_id)
        if not is_new:
            log.info("Webhook: update_id=%s уже обрабатывался — пропуск", update_id)
            return ok

        # 5. В очередь — и сразу успешный ответ Telegram
        queued = worker.enqueue(IncomingMessage(update_id=update_id, chat_id=chat_id, text=text))
        if not queued:
            log.error("Webhook: сообщение update_id=%s не принято (очередь переполнена)", update_id)
        return ok

    return router
