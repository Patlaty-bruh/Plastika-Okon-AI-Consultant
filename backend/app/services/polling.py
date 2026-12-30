"""Long Polling Telegram Bot API: получение обновлений → быстрый приём → обработка.

Поток: getUpdates → UpdateDispatcher.submit (dedup и ограниченная очередь) → per-chat
worker → проверка доступа/дедуп БД → MessageWorker.handle_message → агент → ответ.
Агент внутри polling-цикла не вызывается.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from typing import Any

from agent.schemas import ClarificationContext, SelectedStep, SelectedTopic, TopicOption
from backend.app.config import BackendSettings
from backend.app.database.admin_store import AdminStore
from backend.app.database.dialog import DialogStore
from backend.app.services.requests import RequestRecord, make_stage, utcnow
from backend.app.services.telegram import TelegramClient, TelegramError
from backend.app.services.worker import IncomingMessage, MessageWorker, clarification_keyboard

log = logging.getLogger(__name__)

UNSUPPORTED_REPLY = "Поддерживаются только текстовые сообщения. Напишите вопрос текстом."

import re

CALLBACK_RE = re.compile(r"^clr:([0-9a-f]{8}):(\d{1,3})$")
CALLBACK_PATTERN = re.compile(r"^clr:([0-9a-f]{8}):(\d{1,3})$")
CLARIFICATION_PAGE_RE = re.compile(r"^clrpg:([0-9a-f]{8}):(\d{1,3})$")
FAQ_CALLBACK_RE = re.compile(r"^faq:(\d{1,9})$")
FAQ_STEP_CALLBACK_RE = re.compile(r"^faqstep:(\d{1,9})$")
FAQ_PAGE_CALLBACK_RE = re.compile(r"^faqpg:(\d{1,9}):(\d{1,3})(?::(\d{1,9}))?$")
STALE_CLARIFICATION_REPLY = "Уточнение уже неактуально."
UNKNOWN_OPTION_REPLY = "Неизвестный вариант. Напишите вопрос заново."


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
        self._submit_update: Any = None

    def set_submit(self, submit_update: Any) -> None:
        """Назначить быстрый приёмник обновлений (обычно UpdateDispatcher.submit)."""
        self._submit_update = submit_update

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
            retry_later = False
            for update in updates:
                update_id = update.get("update_id") if isinstance(update, dict) else None
                try:
                    if self._submit_update is not None:
                        result = await self._submit_update(update)
                        status = getattr(result, "status", None)
                        if status in ("overflow", "shutting_down"):
                            # Не подтверждаем update и не помечаем его обработанным:
                            # Telegram повторно доставит его со следующим getUpdates.
                            log.warning(
                                "Long polling: update_id=%s не принят (%s), offset не сдвигается",
                                update_id, status,
                            )
                            retry_later = True
                            break
                        if status != "accepted":
                            log.info(
                                "Long polling: update_id=%s не принят (%s)",
                                update_id, status,
                            )
                    else:
                        await self.process_update(update)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — ошибка одного обновления не останавливает polling
                    log.exception("Long polling: ошибка обработки обновления")
                if isinstance(update_id, int):
                    # следующий getUpdates с этим offset подтвердит полученные обновления Telegram
                    self.offset = max(self.offset or 0, update_id + 1)
            if retry_later:
                await asyncio.sleep(self._settings.telegram_poll_retry_seconds)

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

    async def _touch_user(self, user_id: int | None, sender: dict[str, Any]) -> tuple[str, str]:
        user_name, username = _sender_info(sender, user_id)
        if self._admin_store is not None and user_id is not None:
            try:
                await asyncio.to_thread(self._admin_store.touch_user, user_id, user_name, username)
            except Exception:  # noqa: BLE001 — сбой таблицы не должен мешать ответу
                log.exception("Не удалось обновить пользователя %s", user_id)
        return user_name, username

    async def process_update(self, update: dict[str, Any]) -> None:
        """Обработать одно обновление Telegram (вызывается per-chat worker'ом диспетчера)."""
        await self._handle_update(update)

    async def process_envelope(self, envelope: Any) -> None:
        """Обработчик UpdateDispatcher: взять payload и время постановки из конверта."""
        await self._handle_update(
            envelope.payload,
            received_at=getattr(envelope, "received_at", None),
            received_mono=getattr(envelope, "received_mono", None),
        )

    async def handle_update(self, update: dict[str, Any]) -> None:
        """Совместимый прямой вызов без диспетчера (используется тестами/утилитами)."""
        await self._handle_update(update)

    async def _process_incoming(
        self,
        record: RequestRecord,
        item: IncomingMessage,
        start_mono: float,
        received_at: Any,
    ) -> None:
        """Добавить stage backend и выполнить обработку сообщения в текущем worker'е."""
        record.stages.append(
            make_stage(
                "backend", "Проверка доступа · request_id создан",
                time.monotonic() - start_mono,
                started_at=received_at, finished_at=utcnow(),
            )
        )
        await self._worker.handle_message(item)

    async def _handle_update(
        self,
        update: dict[str, Any],
        *,
        received_at: Any = None,
        received_mono: float | None = None,
    ) -> None:
        update_id = update.get("update_id")
        callback_query = update.get("callback_query")
        if isinstance(callback_query, dict):
            await self._handle_callback(
                update_id, callback_query,
                received_at=received_at, received_mono=received_mono,
            )
            return
        message = update.get("message")
        if not isinstance(update_id, int) or not isinstance(message, dict):
            log.info("Polling: обновление без message пропущено (update_id=%s)", update_id)
            return
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            log.warning("Polling: обновление %s без chat.id пропущено", update_id)
            return
        chat_type = str(chat.get("type") or "private")
        queued_at = received_at or utcnow()
        queued_mono = received_mono if received_mono is not None else time.monotonic()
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
        await self._track_user(user_id, user_name, username)

        record = RequestRecord(
            request_id=f"req_{uuid.uuid4().hex[:12]}",
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            username=username,
            message=text,
            received_at=queued_at,
        )
        record.stages.append(
            make_stage("telegram_update", "Сообщение получено", time.monotonic() - start_mono,
                       started_at=queued_at, finished_at=utcnow())
        )
        record.queued_at = queued_at
        await self._process_incoming(
            record,
            IncomingMessage(
                update_id=update_id,
                chat_id=chat_id,
                text=text,
                user_id=user_id,
                record=record,
                queued_mono=queued_mono,
                chat_type=chat_type,
            ),
            start_mono,
            queued_at,
        )

    async def _handle_overflow(
        self, update_id: int | None, record: RequestRecord, received_at: Any
    ) -> None:
        log.error("Polling: сообщение update_id=%s не принято (очередь переполнена)", update_id)
        record.stages.append(
            make_stage("backend", "Очередь переполнена", 0.0,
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

    async def _track_user(self, user_id: int | None, user_name: str, username: str) -> None:
        if self._admin_store is not None and user_id is not None:
            try:
                await asyncio.to_thread(self._admin_store.touch_user, user_id, user_name, username)
            except Exception:  # noqa: BLE001 — сбой таблицы не должен мешать ответу
                log.exception("Не удалось обновить пользователя %s", user_id)

    async def _handle_callback(
        self,
        update_id: Any,
        callback_query: dict[str, Any],
        *,
        received_at: Any = None,
        received_mono: float | None = None,
    ) -> None:
        """Нажатие inline-кнопки выбора темы: атомарный выбор уточнения → очередь."""
        callback_id = callback_query.get("id")
        if not isinstance(callback_id, str) or not isinstance(update_id, int):
            return
        message = callback_query.get("message") if isinstance(callback_query.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            log.warning("Polling: callback без chat.id пропущен (update_id=%s)", update_id)
            return
        chat_type = str(chat.get("type") or "private")
        callback_message_id = message.get("message_id")
        sender = callback_query.get("from") if isinstance(callback_query.get("from"), dict) else {}
        user_id = sender.get("id") if isinstance(sender.get("id"), int) else None

        async def answer(text: str | None = None) -> None:
            try:
                await self._telegram.answer_callback_query(callback_id, text)
            except TelegramError as exc:
                log.warning("answerCallbackQuery не удался: %s", exc)

        if not await self._is_allowed(chat_id, user_id):
            log.warning(
                "Callback отклонён: chat_id=%s user_id=%s отсутствуют в ALLOWED_CHAT_ID", chat_id, user_id
            )
            await answer()
            return
        is_new = await asyncio.to_thread(self._store.register_update, update_id)
        if not is_new:
            log.info("Polling: update_id=%s уже обрабатывался — пропуск callback", update_id)
            await answer()
            return

        data = callback_query.get("data")
        faq_match = FAQ_CALLBACK_RE.match(data) if isinstance(data, str) else None
        faq_page_match = FAQ_PAGE_CALLBACK_RE.match(data) if isinstance(data, str) else None
        faq_step_match = FAQ_STEP_CALLBACK_RE.match(data) if isinstance(data, str) else None
        if faq_match is not None or faq_page_match is not None or faq_step_match is not None:
            await self._handle_faq_callback(
                update_id=update_id,
                chat_id=chat_id,
                chat_type=chat_type,
                callback_message_id=(
                    callback_message_id if isinstance(callback_message_id, int) else None
                ),
                sender=sender,
                user_id=user_id,
                faq_match=faq_match,
                faq_page_match=faq_page_match,
                faq_step_match=faq_step_match,
                answer=answer,
                received_at=received_at,
                received_mono=received_mono,
            )
            return
        page_match = CLARIFICATION_PAGE_RE.match(data) if isinstance(data, str) else None
        if page_match is not None:
            await self._handle_clarification_page(
                chat_id=chat_id,
                callback_message_id=(
                    callback_message_id if isinstance(callback_message_id, int) else None
                ),
                match=page_match,
                answer=answer,
            )
            return
        match = CALLBACK_RE.match(data) if isinstance(data, str) else None
        if match is None:
            log.warning("Callback: некорректный идентификатор %r", data)
            await answer("Уточнение уже неактуально.")
            return
        clarification_id, index_raw = match.group(1), match.group(2)
        index = int(index_raw)

        consume = getattr(self._store, "consume_clarification", None)
        row = None
        if consume is not None:
            try:
                try:
                    row = await asyncio.to_thread(consume, clarification_id, chat_id, index)
                except TypeError:
                    # совместимость с упрощёнными тестовыми/внешними хранилищами
                    row = await asyncio.to_thread(consume, clarification_id, chat_id)
            except (IndexError, KeyError):
                log.warning("Callback: вариант %s вне диапазона (уточнение %s)", index, clarification_id)
                await answer("Неизвестный вариант.")
                return
            except Exception:  # noqa: BLE001
                log.exception("Не удалось забрать уточнение %s", clarification_id)
        if row is None:
            log.info("Callback: уточнение %s не найдено или уже обработано", clarification_id)
            await answer("Уточнение уже неактуально.")
            return
        options = row.get("topic_options") if isinstance(row.get("topic_options"), list) else []
        if index < 0 or index >= len(options):
            log.warning("Callback: вариант %s вне диапазона (уточнение %s)", index, clarification_id)
            await answer("Неизвестный вариант.")
            return
        option = options[index]
        if not isinstance(option, dict) or not str(option.get("title") or "").strip():
            log.warning("Callback: некорректный вариант %r", option)
            await answer("Уточнение уже неактуально.")
            return
        option_title = str(option["title"]).strip()
        # process_id=None — вариант-продолжение (ответ на вопрос LLM №2): отправляем текст.
        # step_process_id — кнопка конкретного шага: передаём шаг агенту явно.
        selected: SelectedTopic | None = None
        selected_step: SelectedStep | None = None
        if option.get("process_id") is not None:
            try:
                selected = SelectedTopic(
                    process_id=int(option["process_id"]), title=option_title,
                )
            except (KeyError, TypeError, ValueError):
                log.warning("Callback: некорректный вариант %r", option)
                await answer("Уточнение уже неактуально.")
                return
        elif option.get("step_process_id") is not None:
            try:
                raw_order = option.get("step_order")
                order = int(raw_order) if raw_order is not None else None
                selected_step = SelectedStep(
                    process_id=int(option["step_process_id"]),
                    order_number=order,
                    title=option_title,
                )
            except (KeyError, TypeError, ValueError):
                log.warning("Callback: некорректный вариант шага %r", option)
                await answer("Уточнение уже неактуально.")
                return

        keyboard_message_id = row.get("message_id")
        if not isinstance(keyboard_message_id, int):
            keyboard_message_id = callback_message_id if isinstance(callback_message_id, int) else None
        async def remove_keyboard() -> None:
            if keyboard_message_id is None:
                return
            try:
                await self._telegram.edit_message_reply_markup(chat_id, keyboard_message_id, None)
            except (TelegramError, AttributeError) as exc:
                log.warning("Callback: не удалось убрать клавиатуру %s: %s", keyboard_message_id, exc)

        # снятие клавиатуры и answerCallbackQuery независимы — отправляем параллельно
        if keyboard_message_id is not None:
            await asyncio.gather(remove_keyboard(), answer())
        else:
            await answer()

        queued_at = received_at or utcnow()
        queued_mono = received_mono if received_mono is not None else time.monotonic()
        start_mono = time.monotonic()
        clarification_context: dict[str, Any] | None = None
        if selected is not None:
            original_message = str(row.get("original_message") or selected.title)
        elif selected_step is not None:
            original_message = _step_note(selected_step)
            snapshot: list[TopicOption] = []
            for raw_option in options:
                if isinstance(raw_option, dict):
                    try:
                        snapshot.append(TopicOption.model_validate(raw_option))
                    except Exception:  # noqa: BLE001
                        continue
            clarification_context = ClarificationContext(
                original_message=str(row.get("original_message") or option_title),
                clarification_message=row.get("clarification_message"),
                topic_options=snapshot,
            ).model_dump(exclude_none=True)
        else:
            original_message = option_title
        user_name, username = _sender_info(sender, user_id)
        await self._track_user(user_id, user_name, username)
        record = RequestRecord(
            request_id=f"req_{uuid.uuid4().hex[:12]}",
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            username=username,
            message=original_message,
            received_at=queued_at,
        )
        if selected is not None:
            stage_subtitle = f"Выбрана тема: {selected.title}"
        elif selected_step is not None:
            stage_subtitle = f"Выбран шаг: {selected_step.title}"
        else:
            stage_subtitle = f"Выбран вариант: {option_title}"
        record.stages.append(
            make_stage("telegram_update", stage_subtitle,
                       time.monotonic() - start_mono,
                       started_at=queued_at, finished_at=utcnow())
        )
        record.queued_at = queued_at
        await self._process_incoming(
            record,
            IncomingMessage(
                update_id=update_id,
                chat_id=chat_id,
                text=original_message,
                user_id=user_id,
                record=record,
                queued_mono=queued_mono,
                chat_type=chat_type,
                selected_topic=selected.model_dump() if selected is not None else None,
                selected_step=selected_step.model_dump() if selected_step is not None else None,
                clarification_context=clarification_context,
                from_callback=selected is not None,
            ),
            start_mono,
            queued_at,
        )

    async def _handle_clarification_page(
        self,
        *,
        chat_id: int,
        callback_message_id: int | None,
        match: re.Match[str],
        answer,
    ) -> None:
        """Перелистнуть страницу кнопок уточнения: без LLM, без очереди и без consume."""
        clarification_id = match.group(1)
        page = int(match.group(2))
        getter = getattr(self._store, "get_clarification", None)
        row = None
        if getter is not None:
            try:
                row = await asyncio.to_thread(getter, clarification_id, chat_id)
            except Exception:  # noqa: BLE001
                log.exception("Не удалось прочитать уточнение %s", clarification_id)
        if row is None:
            log.info(
                "Callback: уточнение %s не найдено, уже обработано или устарело", clarification_id
            )
            await answer(STALE_CLARIFICATION_REPLY)
            return
        options = row.get("topic_options") if isinstance(row.get("topic_options"), list) else []
        keyboard = clarification_keyboard(clarification_id, options, page)
        message_id = row.get("message_id")
        if not isinstance(message_id, int):
            message_id = callback_message_id

        async def edit_keyboard() -> None:
            if message_id is None:
                return
            try:
                await self._telegram.edit_message_reply_markup(
                    chat_id, message_id, keyboard
                )
            except (TelegramError, AttributeError) as exc:
                log.warning(
                    "Callback: не удалось перелистнуть клавиатуру %s: %s", message_id, exc
                )

        if message_id is not None:
            await asyncio.gather(edit_keyboard(), answer())
        else:
            await answer()

    async def _handle_faq_callback(
        self,
        *,
        update_id: int,
        chat_id: int,
        chat_type: str,
        callback_message_id: int | None,
        sender: dict[str, Any],
        user_id: int | None,
        faq_match: re.Match[str] | None,
        faq_page_match: re.Match[str] | None,
        faq_step_match: re.Match[str] | None = None,
        answer: Any = None,
        received_at: Any = None,
        received_mono: float | None = None,
    ) -> None:
        """Нажатие кнопки готового ответа FAQ, шага или стрелки перелистывания."""
        queued_at = received_at or utcnow()
        queued_mono = received_mono if received_mono is not None else time.monotonic()
        start_mono = time.monotonic()
        faq_step: dict[str, Any] | None = None
        if faq_step_match is not None:
            step_id = int(faq_step_match.group(1))

            async def remove_step_keyboard() -> None:
                if callback_message_id is None:
                    return
                try:
                    await self._telegram.edit_message_reply_markup(
                        chat_id, callback_message_id, None
                    )
                except (TelegramError, AttributeError) as exc:
                    log.warning(
                        "FAQ: не удалось убрать клавиатуру %s: %s", callback_message_id, exc
                    )

            if callback_message_id is not None:
                await asyncio.gather(remove_step_keyboard(), answer())
            else:
                await answer()
            faq_id = None
            faq_page = None
            faq_step = {"step_id": step_id}
            callback_text = f"FAQ: выбран шаг #{step_id}"
            stage_subtitle = f"FAQ: выбран шаг #{step_id}"
        elif faq_page_match is not None:
            process_id = int(faq_page_match.group(1))
            page = int(faq_page_match.group(2))
            exclude_step_id = (
                int(faq_page_match.group(3)) if faq_page_match.group(3) else None
            )
            await answer()
            faq_id: int | None = None
            faq_page: dict[str, Any] | None = {
                "process_id": process_id,
                "page": page,
                "exclude_step_id": exclude_step_id,
            }
            callback_text = f"FAQ: страница кнопок {page + 1} (процесс {process_id})"
            stage_subtitle = f"FAQ: перелистывание кнопок (страница {page + 1})"
        else:
            if faq_match is None:
                await answer()
                return
            faq_id = int(faq_match.group(1))
            faq_page = None

            async def remove_keyboard() -> None:
                if callback_message_id is None:
                    return
                try:
                    await self._telegram.edit_message_reply_markup(
                        chat_id, callback_message_id, None
                    )
                except (TelegramError, AttributeError) as exc:
                    log.warning(
                        "FAQ: не удалось убрать клавиатуру %s: %s", callback_message_id, exc
                    )

            if callback_message_id is not None:
                await asyncio.gather(remove_keyboard(), answer())
            else:
                await answer()
            callback_text = f"FAQ #{faq_id}"
            stage_subtitle = f"FAQ: выбран готовый ответ #{faq_id}"

        user_name, username = _sender_info(sender, user_id)
        await self._track_user(user_id, user_name, username)
        record = RequestRecord(
            request_id=f"req_{uuid.uuid4().hex[:12]}",
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            username=username,
            message=callback_text,
            received_at=queued_at,
        )
        record.stages.append(
            make_stage(
                "telegram_update", stage_subtitle,
                time.monotonic() - start_mono,
                started_at=queued_at, finished_at=utcnow(),
            )
        )
        record.queued_at = queued_at
        await self._process_incoming(
            record,
            IncomingMessage(
                update_id=update_id,
                chat_id=chat_id,
                text="",
                user_id=user_id,
                record=record,
                queued_mono=queued_mono,
                chat_type=chat_type,
                faq_id=faq_id,
                faq_page=faq_page,
                faq_step=faq_step,
                callback_message_id=callback_message_id,
                from_callback=faq_step is None,
            ),
            start_mono,
            queued_at,
        )

    async def _reply(self, chat_id: int, text: str) -> None:
        try:
            await self._telegram.send_message(chat_id, text)
        except TelegramError as exc:
            log.error("Не удалось ответить в chat_id=%s: %s", chat_id, exc)


def _step_note(step: SelectedStep) -> str:
    """Пометка в истории и в чате вместо сообщения пользователя."""
    title = step.title.strip()
    if not title:
        return "Вы выбрали шаг"
    if title.lower().startswith("шаг"):
        return f"Вы выбрали {title[0].lower() + title[1:]}"
    if step.order_number is not None:
        return f"Вы выбрали шаг {step.order_number}. {title}"
    return f"Вы выбрали: {title}"


def _sender_info(sender: dict[str, Any], user_id: int | None) -> tuple[str, str]:
    parts = [str(sender.get("first_name") or "").strip(), str(sender.get("last_name") or "").strip()]
    name = " ".join(part for part in parts if part).strip()
    username = str(sender.get("username") or "").strip().lstrip("@")
    if not name:
        name = f"Пользователь {user_id}" if user_id is not None else "Пользователь Telegram"
    return name, username
