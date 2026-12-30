"""Быстрый приём Telegram-обновлений и диспетчер обработки по чатам.

Webhook/Long Polling только извлекают update_id/chat_id/текст, проверяют дубликаты
в памяти и кладут обновление в ограниченную asyncio.Queue. Дальше intake раскладывает
обновления по mailbox'ам чатов, а фиксированный пул worker-задач обрабатывает разные
чаты параллельно, сохраняя строгий порядок сообщений внутри одного chat_id.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from backend.app.config import BackendSettings
from backend.app.database.admin_store import AdminStore
from backend.app.services.requests import utcnow

log = logging.getLogger(__name__)

SUBMIT_ACCEPTED = "accepted"
SUBMIT_DUPLICATE = "duplicate"
SUBMIT_OVERFLOW = "overflow"
SUBMIT_SHUTTING_DOWN = "shutting_down"
SUBMIT_INVALID = "invalid"


@dataclass(slots=True)
class UpdateEnvelope:
    """Минимальные извлечённые поля Telegram Update + исходный payload."""

    update_id: int
    chat_id: int
    kind: str  # message | callback_query
    text: str
    payload: dict[str, Any]
    received_at: Any
    received_mono: float


@dataclass(slots=True)
class SubmitResult:
    status: str

    @property
    def accepted(self) -> bool:
        return self.status == SUBMIT_ACCEPTED


def parse_update(payload: Any) -> UpdateEnvelope | None:
    """Извлечь update_id, chat_id, тип и текст без обращения к БД/Telegram API."""
    if not isinstance(payload, dict):
        return None
    update_id = payload.get("update_id")
    if not isinstance(update_id, int) or isinstance(update_id, bool):
        return None
    kind = ""
    chat_id: Any = None
    text = ""
    callback = payload.get("callback_query")
    if isinstance(callback, dict):
        kind = "callback_query"
        message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = chat.get("id")
        raw_data = callback.get("data")
        text = raw_data.strip() if isinstance(raw_data, str) else ""
    else:
        message = payload.get("message")
        if not isinstance(message, dict):
            return None
        kind = "message"
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = chat.get("id")
        raw_text = message.get("text")
        text = raw_text.strip() if isinstance(raw_text, str) else ""
    if not isinstance(chat_id, int) or isinstance(chat_id, bool):
        return None
    now = time.monotonic()
    return UpdateEnvelope(
        update_id=update_id,
        chat_id=chat_id,
        kind=kind,
        text=text,
        payload=payload,
        received_at=utcnow(),
        received_mono=now,
    )


class UpdateDeduper:
    """Ограниченный in-memory dedup по update_id (LRU-вытеснение + TTL)."""

    def __init__(
        self,
        *,
        maxsize: int = 10000,
        ttl_seconds: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._maxsize = max(1, int(maxsize))
        self._ttl = max(0.0, float(ttl_seconds))
        self._clock = clock
        self._items: OrderedDict[int, float] = OrderedDict()

    def _purge(self, now: float) -> None:
        if self._ttl <= 0:
            return
        while self._items:
            update_id, seen_at = next(iter(self._items.items()))
            if now - seen_at <= self._ttl:
                break
            self._items.popitem(last=False)

    def has(self, update_id: int, *, now: float | None = None) -> bool:
        current = self._clock() if now is None else now
        self._purge(current)
        return update_id in self._items

    def add(self, update_id: int, *, now: float | None = None) -> None:
        current = self._clock() if now is None else now
        self._purge(current)
        if update_id in self._items:
            self._items.move_to_end(update_id)
        self._items[update_id] = current
        while len(self._items) > self._maxsize:
            self._items.popitem(last=False)

    def __len__(self) -> int:
        return len(self._items)


class UpdateDispatcher:
    """Ограниченная очередь + intake + фиксированный пул per-chat обработчиков."""

    def __init__(
        self,
        settings: BackendSettings,
        handler: Callable[[UpdateEnvelope], Awaitable[None]],
        *,
        admin_store: AdminStore | None = None,
        dedup: UpdateDeduper | None = None,
    ) -> None:
        self._settings = settings
        self._handler = handler
        self._admin_store = admin_store
        self._max_waiting = max(1, int(settings.queue_maxsize))
        self._worker_count = max(1, int(settings.max_concurrent_chats))
        self._dedup = dedup or UpdateDeduper(
            maxsize=settings.update_dedup_maxsize,
            ttl_seconds=settings.update_dedup_ttl_seconds,
        )
        self._input: asyncio.Queue[UpdateEnvelope] = asyncio.Queue(maxsize=self._max_waiting)
        self._ready: asyncio.Queue[int | None] = asyncio.Queue()
        self._pending: dict[int, deque[UpdateEnvelope]] = {}
        self._busy_chats: set[int] = set()
        self._submit_lock = asyncio.Lock()
        self._waiting_count = 0
        self._closing = False
        self._started = False
        self._intake_task: asyncio.Task[None] | None = None
        self._worker_tasks: list[asyncio.Task[None]] = []
        self.busy = 0

    # ---------------------------------------------------------------- жизненный цикл

    def start(self) -> None:
        if self._started:
            return
        if self._closing:
            raise RuntimeError("Диспетчер уже остановлен")
        self._started = True
        self._intake_task = asyncio.create_task(self._intake(), name="telegram-intake")
        self._worker_tasks = [
            asyncio.create_task(self._worker(i), name=f"telegram-worker-{i + 1}")
            for i in range(self._worker_count)
        ]

    def begin_shutdown(self) -> None:
        """Запретить приём новых обновлений (webhook сразу начнёт отвечать 503)."""
        self._closing = True

    async def stop(self, grace_seconds: float | None = None) -> None:
        """Запретить приём, дождаться уже принятых задач (в пределах grace) и остановить workers."""
        self._closing = True
        if not self._started:
            return
        self._started = False
        intake = self._intake_task
        self._intake_task = None
        if intake is not None:
            intake.cancel()
            try:
                await intake
            except asyncio.CancelledError:
                pass
        # Принятые до shutdown обновления из входной очереди переносим в mailbox'ы,
        # чтобы успеть обработать их в пределах grace-периода.
        while True:
            try:
                envelope = self._input.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._schedule(envelope)
        timeout = self._settings.shutdown_grace_seconds if grace_seconds is None else grace_seconds
        deadline = asyncio.get_running_loop().time() + max(0.0, float(timeout))
        while self._has_work() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        dropped = 0
        if self._has_work():
            dropped = self._drop_waiting()
            log.warning(
                "Диспетчер остановлен по таймауту %.1fс: отброшено ожидающих=%d, активных=%d",
                float(timeout), dropped, self.busy,
            )
        tasks = self._worker_tasks
        self._worker_tasks = []
        if tasks:
            while True:
                try:
                    self._ready.get_nowait()
                except asyncio.QueueEmpty:
                    break
            for _ in range(len(tasks)):
                self._ready.put_nowait(None)
            if self._has_work():
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            else:
                done, pending = await asyncio.wait(tasks, timeout=1.0)
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                for task in done:
                    try:
                        task.result()
                    except (asyncio.CancelledError, Exception):  # noqa: BLE001
                        pass
        log.info(
            "Диспетчер остановлен: отброшено ожидающих=%d, активных=%d",
            dropped, self.busy,
        )

    def _has_work(self) -> bool:
        return bool(self.busy or self._pending or not self._input.empty())

    def _schedule(self, envelope: UpdateEnvelope) -> None:
        """Разложить конверт в mailbox чата и при необходимости разбудить worker."""
        chat_id = envelope.chat_id
        queue = self._pending.get(chat_id)
        if queue is None:
            queue = deque()
            self._pending[chat_id] = queue
        need_ready = not queue and chat_id not in self._busy_chats
        queue.append(envelope)
        if need_ready:
            self._ready.put_nowait(chat_id)

    def _drop_waiting(self) -> int:
        dropped = self._waiting_count
        self._pending.clear()
        while True:
            try:
                self._input.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._waiting_count = 0
        return dropped

    # ---------------------------------------------------------------- приём (webhook/polling)

    async def submit(self, payload: Any) -> SubmitResult:
        """Проверить дубликат и быстро поставить обновление в ограниченную очередь."""
        envelope = parse_update(payload)
        if envelope is None:
            return SubmitResult(SUBMIT_INVALID)
        async with self._submit_lock:
            if self._closing:
                return SubmitResult(SUBMIT_SHUTTING_DOWN)
            now = envelope.received_mono
            if self._dedup.has(envelope.update_id, now=now):
                log.info(
                    "Обновление update_id=%s уже принято — дубль проигнорирован",
                    envelope.update_id,
                )
                return SubmitResult(SUBMIT_DUPLICATE)
            if self._waiting_count >= self._max_waiting or self._input.full():
                log.warning(
                    "Очередь переполнена (maxsize=%d): update_id=%s chat_id=%s отклонён",
                    self._max_waiting, envelope.update_id, envelope.chat_id,
                )
                return SubmitResult(SUBMIT_OVERFLOW)
            try:
                self._input.put_nowait(envelope)
            except asyncio.QueueFull:
                log.warning(
                    "Очередь переполнена (maxsize=%d): update_id=%s chat_id=%s отклонён",
                    self._max_waiting, envelope.update_id, envelope.chat_id,
                )
                return SubmitResult(SUBMIT_OVERFLOW)
            self._waiting_count += 1
            self._dedup.add(envelope.update_id, now=now)
            log.info(
                "Обновление принято: update_id=%s chat_id=%s kind=%s waiting=%d",
                envelope.update_id, envelope.chat_id, envelope.kind, self._waiting_count,
            )
            return SubmitResult(SUBMIT_ACCEPTED)

    # ---------------------------------------------------------------- intake / workers

    async def _intake(self) -> None:
        while True:
            envelope = await self._input.get()
            try:
                self._schedule(envelope)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — ошибка раскладки не должна останавливать intake
                self._release_waiting()
                log.exception("Intake: ошибка раскладки update_id=%s", envelope.update_id)

    async def _worker(self, number: int) -> None:
        while True:
            chat_id = await self._ready.get()
            if chat_id is None:
                return
            queue = self._pending.get(chat_id)
            if not queue:
                continue
            envelope = queue.popleft()
            self._busy_chats.add(chat_id)
            self._release_waiting()
            self.busy += 1
            try:
                await self._handler(envelope)
            except asyncio.CancelledError:
                log.info("Dispatcher worker %d: обработка update_id=%s отменена", number, envelope.update_id)
                raise
            except Exception:  # noqa: BLE001 — ошибка одного обновления не останавливает worker
                log.exception(
                    "Dispatcher worker %d: ошибка update_id=%s chat_id=%s",
                    number, envelope.update_id, envelope.chat_id,
                )
            finally:
                self.busy = max(0, self.busy - 1)
                self._busy_chats.discard(chat_id)
                if self._pending.get(chat_id):
                    self._ready.put_nowait(chat_id)
                else:
                    self._pending.pop(chat_id, None)

    def _release_waiting(self) -> None:
        self._waiting_count = max(0, self._waiting_count - 1)

    # ---------------------------------------------------------------- мониторинг

    async def queue_stats(self) -> dict[str, Any]:
        avg_wait = None
        if self._admin_store is not None:
            try:
                avg_wait = await asyncio.to_thread(self._admin_store.queue_avg_wait)
            except Exception:  # noqa: BLE001 — мониторинг не должен ломать обработку
                log.exception("Не удалось вычислить среднее ожидание очереди")
        return {
            "size": self._waiting_count,
            "active_tasks": self.busy,
            "avg_wait_sec": float(avg_wait or 0.0),
            "maxsize": self._max_waiting,
            "worker_count": self._worker_count,
            "pending_chats": len(self._pending),
        }

    @property
    def waiting(self) -> int:
        return self._waiting_count

    @property
    def dedup(self) -> UpdateDeduper:
        return self._dedup


__all__ = [
    "SUBMIT_ACCEPTED",
    "SUBMIT_DUPLICATE",
    "SUBMIT_OVERFLOW",
    "SUBMIT_SHUTTING_DOWN",
    "SUBMIT_INVALID",
    "SubmitResult",
    "UpdateDeduper",
    "UpdateDispatcher",
    "UpdateEnvelope",
    "parse_update",
]
