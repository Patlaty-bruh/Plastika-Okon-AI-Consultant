"""Long Polling Telegram Bot API: получение обновлений → проверка → asyncio.Queue.

Поток: getUpdates → фильтры (тип, разрешённый chat/user, дедуп update_id) → очередь
MessageWorker → агент → отправка ответа. Агент внутри polling-цикла не вызывается.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from backend.app.config import BackendSettings
from backend.app.database.admin_store import AdminStore
from backend.app.database.dialog import DialogStore
from backend.app.services.requests import RequestRecord, make_stage, utcnow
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
        admin_store: AdminStore | None = None,
    ) -> None:
        self._settings = settings
        self._telegram = telegram
        self._store = store
        self._worker = worker
        self._admin_store = admin_store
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

    async def _is_allowed(self, chat_id: int, user_id: int | None) -> bool:
        """Доступ: таблица пользователей (админка) + список ALLOWED_CHAT_ID из .env."""
        env_allowed = self._settings.allowed_chat_ids
        verdict: bool | None = None
        if self._admin_store is not None:
            try:
                verdict = await asyncio.to_thread(
                    self._admin_store.is_allowed, [chat_id, user_id]
                )
            except Exception:  # noqa: BLE001 — сбой таблицы не должен ломать фильтр .env
                log.exception("Не удалось проверить доступ по таблице пользователей")
        if verdict is not None:
            return verdict
        return chat_id in env_allowed or user_id in env_allowed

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
        received_at = utcnow()
        start_mono = time.monotonic()
        sender = message.get("from") if isinstance(message.get("from"), dict) else {}
        user_id = sender.get("id") if isinstance(sender.get("id"), int) else None
        if not await self._is_allowed(chat_id, user_id):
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

        user_name, username = _sender_info(sender, user_id)
        if self._admin_store is not None and user_id is not None:
            try:
                await asyncio.to_thread(self._admin_store.touch_user, user_id, user_name, username)
            except Exception:  # noqa: BLE001 — сбой таблицы не должен мешать ответу
                log.exception("Не удалось обновить пользователя %s", user_id)

        record = RequestRecord(
            request_id=f"req_{uuid.uuid4().hex[:12]}",
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            username=username,
            message=text,
            received_at=received_at,
        )
        record.stages.append(
            make_stage("telegram_update", "Сообщение получено", time.monotonic() - start_mono,
                       started_at=received_at, finished_at=utcnow())
        )
        record.queued_at = utcnow()
        queued = self._worker.enqueue(
            IncomingMessage(
                update_id=update_id,
                chat_id=chat_id,
                text=text,
                user_id=user_id,
                record=record,
                queued_mono=time.monotonic(),
            )
        )
        if queued:
            record.stages.append(
                make_stage("backend", "Проверка доступа · request_id создан",
                           time.monotonic() - start_mono, started_at=received_at,
                           finished_at=utcnow())
            )
        else:
            log.error("Polling: сообщение update_id=%s не принято (очередь переполнена)", update_id)
            record.stages.append(
                make_stage("backend", "Очередь переполнена", time.monotonic() - start_mono,
                           status="error", error="Очередь переполнена",
                           started_at=received_at, finished_at=utcnow())
            )
            if self._admin_store is not None:
                record.status = "error"
                record.error = "Очередь переполнена"
                record.finished_at = utcnow()
                record.duration_sec = (record.finished_at - received_at).total_seconds()
                try:
                    await asyncio.to_thread(self._admin_store.save_request, record.to_row())
                except Exception:  # noqa: BLE001
                    log.exception("Не удалось сохранить запрос %s в журнал", record.request_id)

    async def _reply(self, chat_id: int, text: str) -> None:
        try:
            await self._telegram.send_message(chat_id, text)
        except TelegramError as exc:
            log.error("Не удалось ответить в chat_id=%s: %s", chat_id, exc)


def _sender_info(sender: dict[str, Any], user_id: int | None) -> tuple[str, str]:
    parts = [str(sender.get("first_name") or "").strip(), str(sender.get("last_name") or "").strip()]
    name = " ".join(part for part in parts if part).strip()
    username = str(sender.get("username") or "").strip().lstrip("@")
    if not name:
        name = f"Пользователь {user_id}" if user_id is not None else "Пользователь Telegram"
    return name, username
