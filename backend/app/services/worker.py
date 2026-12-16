"""Последовательная обработка сообщений Telegram: одна очередь и один consumer."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from agent.schemas import AgentResult, Attachment, Message
from backend.app.config import BackendSettings
from backend.app.database.dialog import DialogStore
from backend.app.services.agent_client import AgentClient, AgentClientError
from backend.app.services.attachments import resolve_attachment
from backend.app.services.telegram import TelegramClient, TelegramError

log = logging.getLogger(__name__)

ERROR_REPLY = "Не удалось обработать сообщение. Попробуйте повторить вопрос позже."


@dataclass(slots=True)
class IncomingMessage:
    """Сообщение из Telegram-обновления, поставленное в очередь."""

    update_id: int
    chat_id: int
    text: str


class MessageWorker:
    """Очередь входящих сообщений + один фоновый consumer (строго по очереди).

    Очередь живёт в памяти процесса: при перезапуске backend'а необработанные
    сообщения теряются (повторная доставка Telegram отсекается по update_id).
    """

    def __init__(
        self,
        settings: BackendSettings,
        *,
        agent: AgentClient,
        telegram: TelegramClient,
        store: DialogStore,
    ) -> None:
        self._settings = settings
        self._agent = agent
        self._telegram = telegram
        self._store = store
        self._roots = settings.attachment_roots()
        self.queue: asyncio.Queue[IncomingMessage] = asyncio.Queue(maxsize=settings.queue_maxsize)
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._consume(), name="telegram-consumer")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    def enqueue(self, item: IncomingMessage) -> bool:
        """Поставить сообщение в очередь; False — очередь переполнена."""
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            log.warning(
                "Очередь переполнена (maxsize=%d): update_id=%s отклонён",
                self._settings.queue_maxsize, item.update_id,
            )
            return False
        return True

    async def _consume(self) -> None:
        while True:
            item = await self.queue.get()
            try:
                await self.handle_message(item)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — ошибка одного сообщения не останавливает consumer
                log.exception("Ошибка обработки сообщения update_id=%s", item.update_id)
            finally:
                self.queue.task_done()

    async def handle_message(self, item: IncomingMessage) -> None:
        history, state = await asyncio.to_thread(
            self._store.load_dialog, item.chat_id, self._settings.history_limit
        )
        try:
            result: AgentResult = await self._agent.process(item.text, history, state)
        except AgentClientError as exc:
            log.error("Агент не ответил (update_id=%s): %s", item.update_id, exc)
            await self._send_text(item.chat_id, ERROR_REPLY)
            return

        # сохраняем диалог до отправки вложений: сбой Telegram не должен терять историю и state
        await asyncio.to_thread(
            self._store.save_turn, item.chat_id, item.text, result.message, result.state.to_dict()
        )
        await self._send_text(item.chat_id, result.message)
        await self._send_attachments(item.chat_id, result.attachments)

    async def _send_text(self, chat_id: int, text: str) -> None:
        try:
            await self._telegram.send_message(chat_id, text)
        except TelegramError as exc:
            log.error("Не удалось отправить текст в chat_id=%s: %s", chat_id, exc)

    async def _send_attachments(self, chat_id: int, attachments: list[Attachment]) -> None:
        for attachment in attachments:
            path = resolve_attachment(attachment, self._roots)
            if path is None:
                continue
            caption = (attachment.description or "").strip() or None
            try:
                if attachment.type == "image":
                    await self._telegram.send_photo(chat_id, path, caption)
                else:
                    await self._telegram.send_document(chat_id, path, caption)
            except TelegramError as exc:
                # ошибка одного вложения не мешает отправить остальные
                log.error("Не удалось отправить вложение %s (chat_id=%s): %s", path.name, chat_id, exc)


__all__ = ["IncomingMessage", "MessageWorker", "ERROR_REPLY", "Message"]
