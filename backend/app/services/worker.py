"""Последовательная обработка сообщений Telegram: одна очередь и один consumer."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from agent.schemas import AgentResult, Attachment, Message
from backend.app.config import BackendSettings
from backend.app.database.admin_store import AdminStore
from backend.app.database.dialog import DialogStore
from backend.app.services.agent_client import AgentClient, AgentClientError
from backend.app.services.attachments import resolve_attachment
from backend.app.services.requests import RequestRecord, make_stage, utcnow
from backend.app.services.telegram import TelegramClient, TelegramError

log = logging.getLogger(__name__)

ERROR_REPLY = "Не удалось обработать сообщение. Попробуйте повторить вопрос позже."


@dataclass(slots=True)
class IncomingMessage:
    """Сообщение из Telegram-обновления, поставленное в очередь."""

    update_id: int
    chat_id: int
    text: str
    user_id: int | None = None
    record: RequestRecord | None = None
    queued_mono: float | None = None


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
        admin_store: AdminStore | None = None,
    ) -> None:
        self._settings = settings
        self._agent = agent
        self._telegram = telegram
        self._store = store
        self._admin_store = admin_store
        self._roots = settings.attachment_roots()
        self.queue: asyncio.Queue[IncomingMessage] = asyncio.Queue(maxsize=settings.queue_maxsize)
        self._task: asyncio.Task | None = None
        # сколько сообщений обрабатывается прямо сейчас (для мониторинга админки)
        self.busy = 0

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

    async def queue_stats(self) -> dict[str, Any]:
        """Фактическое состояние очереди для админ-панели."""
        avg_wait = None
        if self._admin_store is not None:
            try:
                avg_wait = await asyncio.to_thread(self._admin_store.queue_avg_wait)
            except Exception:  # noqa: BLE001 — мониторинг не должен ломать обработку
                log.exception("Не удалось вычислить среднее ожидание очереди")
        return {
            "size": self.queue.qsize(),
            "active_tasks": self.busy,
            "avg_wait_sec": float(avg_wait or 0.0),
            "maxsize": self._settings.queue_maxsize,
        }

    async def _consume(self) -> None:
        while True:
            item = await self.queue.get()
            self.busy += 1
            try:
                await self.handle_message(item)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — ошибка одного сообщения не останавливает consumer
                log.exception("Ошибка обработки сообщения update_id=%s", item.update_id)
            finally:
                self.busy = max(0, self.busy - 1)
                self.queue.task_done()

    async def handle_message(self, item: IncomingMessage) -> None:
        record = item.record
        started_wall = utcnow()
        started_mono = time.monotonic()
        if record is not None:
            record.started_at = started_wall
            wait = started_mono - (item.queued_mono if item.queued_mono is not None else started_mono)
            record.queue_wait_sec = wait
            record.stages.append(
                make_stage(
                    "queue", "Задача добавлена и извлечена", wait,
                    started_at=record.queued_at, finished_at=started_wall,
                )
            )

        history, state = await asyncio.to_thread(
            self._store.load_dialog, item.chat_id, self._settings.history_limit
        )
        agent_started = time.monotonic()
        try:
            result: AgentResult = await self._agent.process(item.text, history, state)
        except AgentClientError as exc:
            agent_sec = time.monotonic() - agent_started
            log.error("Агент не ответил (update_id=%s): %s", item.update_id, exc)
            if record is not None:
                record.agent_sec = agent_sec
                record.stages.append(
                    make_stage("rag_agent", "Ошибка обращения к RAG Agent", agent_sec,
                               status="error", error=str(exc))
                )
            send_sec, send_error = await self._send_text(item.chat_id, ERROR_REPLY)
            if record is not None:
                record.stages.append(self._send_stage(send_sec, send_error))
                await self._finalize(record, status="error", error=str(exc))
            return

        agent_sec = time.monotonic() - agent_started
        if record is not None:
            record.agent_sec = agent_sec
            record.stages.append(
                make_stage(
                    "rag_agent", "SearchPlan сформирован · ответ получен", agent_sec,
                    started_at=started_wall, finished_at=utcnow(),
                )
            )
            self._add_metrics_stages(record, result)

        # сохраняем диалог до отправки вложений: сбой Telegram не должен терять историю и state
        await asyncio.to_thread(
            self._store.save_turn, item.chat_id, item.text, result.message, result.state.to_dict()
        )
        send_started = time.monotonic()
        _, send_error = await self._send_text(item.chat_id, result.message)
        attach_errors = await self._send_attachments(item.chat_id, result.attachments)
        send_sec = time.monotonic() - send_started
        if send_error is None and attach_errors:
            send_error = attach_errors[0]
        if record is not None:
            record.attachments_count = len(result.attachments)
            record.stages.append(self._send_stage(send_sec, send_error))
            status = "not_found" if result.status == "not_found" else "success"
            await self._finalize(record, status=status, agent_status=result.status, error=send_error)

    def _add_metrics_stages(self, record: RequestRecord, result: AgentResult) -> None:
        metrics = result.metrics
        if metrics is not None:
            record.db_sec = metrics.database_sec if metrics.chunks_found is not None else None
            record.llm_sec = metrics.llm_sec if metrics.llm_calls else None
            record.llm_calls = metrics.llm_calls
            record.tokens_in = metrics.tokens_in
            record.tokens_out = metrics.tokens_out
            record.opik_trace_id = metrics.opik_trace_id
        if metrics is not None and metrics.chunks_found is not None:
            record.stages.append(
                make_stage(
                    "database", f"Найдено {metrics.chunks_found} релевантных фрагментов",
                    metrics.database_sec, status="success",
                )
            )
        else:
            record.stages.append(
                make_stage("database", "Поиск по базе знаний не выполнялся", None, status="skipped")
            )
        if metrics is not None and metrics.llm_calls:
            tokens = metrics.tokens_in + metrics.tokens_out
            subtitle = f"Токенов: {tokens}" if tokens else "Ответ сформирован"
            record.stages.append(
                make_stage("llm", subtitle, metrics.llm_sec, status="success")
            )
        else:
            record.stages.append(
                make_stage("llm", "LLM не вызывалась", None, status="skipped")
            )

    def _send_stage(self, duration: float, error: str | None) -> dict:
        if error is None:
            return make_stage("telegram_send", "Ответ успешно отправлен", duration, status="success")
        return make_stage("telegram_send", "Ошибка отправки в Telegram", duration,
                          status="error", error=error)

    async def _finalize(
        self,
        record: RequestRecord,
        *,
        status: str,
        agent_status: str | None = None,
        error: str | None = None,
    ) -> None:
        finished = utcnow()
        record.status = status
        record.error = error
        if agent_status is not None:
            record.agent_status = agent_status
        record.finished_at = finished
        record.duration_sec = (finished - record.received_at).total_seconds()
        if self._admin_store is None:
            return
        try:
            await asyncio.to_thread(self._admin_store.save_request, record.to_row())
        except Exception:  # noqa: BLE001 — сбой журнала не должен ломать ответ пользователю
            log.exception("Не удалось сохранить запрос %s в журнал", record.request_id)

    async def _send_text(self, chat_id: int, text: str) -> tuple[float, str | None]:
        started = time.monotonic()
        try:
            await self._telegram.send_message(chat_id, text)
        except TelegramError as exc:
            log.error("Не удалось отправить текст в chat_id=%s: %s", chat_id, exc)
            return time.monotonic() - started, str(exc)
        return time.monotonic() - started, None

    async def _send_attachments(self, chat_id: int, attachments: list[Attachment]) -> list[str]:
        errors: list[str] = []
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
                errors.append(str(exc))
        return errors


__all__ = ["IncomingMessage", "MessageWorker", "ERROR_REPLY", "Message"]
