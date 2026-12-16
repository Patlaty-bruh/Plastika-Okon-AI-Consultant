"""Long Polling Telegram Bot API: получение обновлений → проверка → asyncio.Queue.

Поток: getUpdates → фильтры (тип, разрешённый chat/user, дедуп update_id) → очередь
MessageWorker → агент → отправка ответа. Агент внутри polling-цикла не вызывается.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from backend.app.config import BackendSettings
from backend.app.database.dialog import DialogStore
from backend.app.services.telegram import TelegramClient, TelegramError
from backend.app.services.worker import IncomingMessage, MessageWorker

log = logging.getLogger(__name__)

UNSUPPORTED_REPLY = "Поддерживаются только текстовые сообщения. Напишите вопрос текстом."


class TelegramPoller:
    """Фоновая задача getUpdates; offset подтверждает полученные обновления Telegram."""

    def __init__(
        self,
        settings: BackendSettings,
        *,
        telegram: TelegramClient,
        store: DialogStore,
        worker: MessageWorker,
    ) -> None:
        self._settings = settings
        self._telegram = telegram
        self._store = store
        self._worker = worker
        self.offset: int | None = None
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="telegram-poller")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _run(self) -> None:
        # Webhook и Long Polling у одного бота несовместимы: один раз на старте снимаем webhook.
        await self._drop_webhook()
        log.info("Long polling запущен (таймаут запроса %d с)", self._settings.telegram_poll_timeout_seconds)
        while True:
            try:
                updates = await self._telegram.get_updates(
                    self.offset, self._settings.telegram_poll_timeout_seconds
                )
            except asyncio.CancelledError:
                raise
            except TelegramError as exc:
                log.error("Long polling: getUpdates не удался: %s", exc)
                await asyncio.sleep(self._settings.telegram_poll_retry_seconds)
                continue
            if not isinstance(updates, list):
                continue
            for update in updates:
                try:
                    await self._handle_update(update)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — ошибка одного обновления не останавливает polling
                    log.exception("Long polling: ошибка обработки обновления")
                update_id = update.get("update_id") if isinstance(update, dict) else None
                if isinstance(update_id, int):
                    # следующий getUpdates с этим offset подтвердит полученные обновления Telegram
                    self.offset = max(self.offset or 0, update_id + 1)

    async def _drop_webhook(self) -> None:
        try:
            info = await self._telegram.get_webhook_info()
        except TelegramError as exc:
            log.warning("Long polling: не удалось вызвать getWebhookInfo: %s", exc)
            return
        url = info.get("url") if isinstance(info, dict) else None
        if not url:
            log.info("Long polling: активный webhook не установлен")
            return
        try:
            await self._telegram.delete_webhook()
        except TelegramError as exc:
            log.error("Long polling: не удалось удалить webhook: %s", exc)
            return
        log.info("Long polling: удалён активный webhook %s", url)

    async def _handle_update(self, update: dict[str, Any]) -> None:
        update_id = update.get("update_id")
        message = update.get("message")
        if not isinstance(update_id, int) or not isinstance(message, dict):
            log.info("Polling: обновление без message пропущено (update_id=%s)", update_id)
            return
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            log.warning("Polling: обновление %s без chat.id пропущено", update_id)
            return
        sender = message.get("from") if isinstance(message.get("from"), dict) else {}
        user_id = sender.get("id")
        allowed = self._settings.allowed_chat_ids
        if chat_id not in allowed and user_id not in allowed:
            log.warning(
                "Polling отклонён: chat_id=%s user_id=%s отсутствуют в ALLOWED_CHAT_ID", chat_id, user_id
            )
            return
        is_new = await asyncio.to_thread(self._store.register_update, update_id)
        if not is_new:
            log.info("Polling: update_id=%s уже обрабатывался — пропуск", update_id)
            return
        raw_text = message.get("text")
        text = raw_text.strip() if isinstance(raw_text, str) else ""
        if not text:
            log.info("Polling: не-текстовое сообщение (update_id=%s)", update_id)
            await self._reply(chat_id, UNSUPPORTED_REPLY)
            return
        queued = self._worker.enqueue(IncomingMessage(update_id=update_id, chat_id=chat_id, text=text))
        if not queued:
            log.error("Polling: сообщение update_id=%s не принято (очередь переполнена)", update_id)

    async def _reply(self, chat_id: int, text: str) -> None:
        try:
            await self._telegram.send_message(chat_id, text)
        except TelegramError as exc:
            log.error("Не удалось ответить в chat_id=%s: %s", chat_id, exc)
