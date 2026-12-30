"""Обработка одного сообщения Telegram: очередь, порядок чатов и лимиты — в UpdateDispatcher."""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.schemas import (
    AgentResult,
    Attachment,
    ClarificationContext,
    FaqButton,
    ImageBlock,
    Message,
    SelectedStep,
    TextBlock,
    TopicOption,
)
from backend.app.config import BackendSettings
from backend.app.database.admin_store import AdminStore
from backend.app.database.dialog import DialogStore
from backend.app.services.agent_client import AgentClient, AgentClientError
from backend.app.services.attachments import resolve_attachment
from backend.app.services.requests import RequestRecord, make_stage, utcnow
from backend.app.services.telegram import TelegramClient, TelegramError

log = logging.getLogger(__name__)

ERROR_REPLY = "Не удалось обработать сообщение. Попробуйте повторить вопрос позже."
START_REPLY = (
    "Здравствуйте! Я консультант по работе в 1С:ERP — помогу с вопросами по программе "
    "и внутренним инструкциям. Чем могу помочь?"
)
CLEAR_CONTEXT_REPLY = "Контекст диалога очищен. Можете задать новый вопрос."
CLEAR_CONTEXT_ERROR_REPLY = "Не удалось очистить контекст диалога. Попробуйте позже."
HANDLED_COMMANDS = ("start", "clearcontext")

# Лимиты ProcessRequest агента: одно сообщение <= 4000, вся история <= 20000 символов.
AGENT_HISTORY_MAX_MESSAGES = 20
AGENT_HISTORY_MESSAGE_MAX_CHARS = 4000
AGENT_HISTORY_TOTAL_MAX_CHARS = 20000


def _trim_history_for_agent(history: list[Message]) -> list[Message]:
    """Обрезать историю под лимиты API агента, сохраняя самые свежие сообщения."""
    trimmed: list[Message] = []
    total = 0
    for message in reversed(history[-AGENT_HISTORY_MAX_MESSAGES:]):
        content = message.content or ""
        if len(content) > AGENT_HISTORY_MESSAGE_MAX_CHARS:
            content = content[: AGENT_HISTORY_MESSAGE_MAX_CHARS - 1] + "…"
        if total + len(content) > AGENT_HISTORY_TOTAL_MAX_CHARS:
            break
        trimmed.append(message.model_copy(update={"content": content}))
        total += len(content)
    trimmed.reverse()
    return trimmed


def _faq_keyboard(buttons: list[FaqButton]) -> dict[str, Any]:
    """Inline-клавиатура готовых ответов FAQ: кнопки по одной в ряд, стрелки — в один ряд."""
    rows: list[list[dict[str, str]]] = []
    navigation: list[dict[str, str]] = []
    for button in buttons:
        label = " ".join(str(button.label or "").split())
        if not label:
            continue
        if button.faq_id is not None:
            rows.append([{
                "text": label[:60],
                "callback_data": f"faq:{int(button.faq_id)}",
            }])
        elif button.step_id is not None:
            rows.append([{
                "text": label[:60],
                "callback_data": f"faqstep:{int(button.step_id)}",
            }])
        elif button.process_id is not None and button.page is not None:
            callback_data = f"faqpg:{int(button.process_id)}:{int(button.page)}"
            if button.exclude_step_id is not None:
                callback_data += f":{int(button.exclude_step_id)}"
            navigation.append({
                "text": label[:60],
                "callback_data": callback_data,
            })
    if navigation:
        rows.append(navigation)
    return {"inline_keyboard": rows}


def _faq_step_note(step: SelectedStep) -> str:
    """Короткая пометка о выбранном шаге (как в обычных кнопках шагов)."""
    title = (step.title or "").strip()
    if title.lower().startswith("шаг"):
        return f"Вы выбрали {title[0].lower() + title[1:]}"
    if step.order_number is not None:
        return f"Вы выбрали шаг {step.order_number}. {title}"
    return f"Вы выбрали: {title}"


CLARIFICATION_PAGE_SIZE = 10


def _clarification_entries(raw_options: list[Any]) -> list[tuple[int, str]]:
    """(индекс в сохранённом списке, подпись) для валидных вариантов кнопок."""
    entries: list[tuple[int, str]] = []
    for index, option in enumerate(raw_options):
        if isinstance(option, dict):
            raw_title = option.get("title")
        else:
            raw_title = getattr(option, "title", None)
        if not isinstance(raw_title, str):
            continue
        title = " ".join(raw_title.split())
        if title:
            entries.append((index, title))
    return entries


def clarification_keyboard(
    clarification_id: str,
    raw_options: list[Any],
    page: int = 0,
) -> dict[str, Any]:
    """Inline-клавиатура вариантов уточнения: до 10 кнопок на страницу + стрелки ◀/▶."""
    entries = _clarification_entries(raw_options)
    if not entries:
        return {"inline_keyboard": []}
    pages = (len(entries) + CLARIFICATION_PAGE_SIZE - 1) // CLARIFICATION_PAGE_SIZE
    current = max(0, min(int(page), pages - 1))
    start = current * CLARIFICATION_PAGE_SIZE
    chunk = entries[start:start + CLARIFICATION_PAGE_SIZE]
    rows: list[list[dict[str, str]]] = [
        [{
            "text": title[:60],
            "callback_data": f"clr:{clarification_id}:{index}",
        }]
        for index, title in chunk
    ]
    navigation: list[dict[str, str]] = []
    if pages > 1:
        if current > 0:
            navigation.append({
                "text": "◀",
                "callback_data": f"clrpg:{clarification_id}:{current - 1}",
            })
        if current < pages - 1:
            navigation.append({
                "text": "▶",
                "callback_data": f"clrpg:{clarification_id}:{current + 1}",
            })
    if navigation:
        rows.append(navigation)
    return {"inline_keyboard": rows}


def parse_command(text: str) -> str | None:
    """Вернуть поддерживаемую команду из сообщения (`/start`, `/clearcontext@Bot`)."""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None
    token = stripped.split(None, 1)[0][1:]
    command = token.split("@", 1)[0].lower()
    return command if command in HANDLED_COMMANDS else None


@dataclass(slots=True)
class IncomingMessage:
    """Сообщение из Telegram-обновления (или выбранная тема кнопкой), поставленное в очередь."""

    update_id: int
    chat_id: int
    text: str
    user_id: int | None = None
    record: RequestRecord | None = None
    queued_mono: float | None = None
    chat_type: str = "private"
    selected_topic: dict[str, Any] | None = None
    selected_step: dict[str, Any] | None = None
    clarification_context: dict[str, Any] | None = None
    faq_id: int | None = None
    faq_page: dict[str, Any] | None = None
    faq_step: dict[str, Any] | None = None
    callback_message_id: int | None = None
    from_callback: bool = False


class BlockSender:
    """Последовательная отправка блоков ответа: черновик текста (стриминг) → финал → картинка."""

    def __init__(
        self,
        settings: BackendSettings,
        telegram: TelegramClient,
        chat_id: int,
        chat_type: str,
    ) -> None:
        self._settings = settings
        self._telegram = telegram
        self._chat_id = chat_id
        self._drafts_enabled = bool(
            settings.telegram_stream_enabled and chat_type == "private"
        )
        self._interval = max(0.0, settings.telegram_draft_interval_seconds)
        self._current: list[str] = []
        self._draft_id = 0
        self._last_draft_at = 0.0
        self._draft_started = False
        self._draft_task: asyncio.Task[None] | None = None
        self.send_sec = 0.0
        self.texts_sent: list[str] = []
        self.images_sent = 0
        self.last_message_id: int | None = None

    # --- текст ---

    def begin_text(self) -> None:
        self._current = []
        self._draft_id = random.randint(1, 2_147_483_647)
        self._last_draft_at = 0.0
        self._draft_started = False

    async def push_text(self, delta: str) -> None:
        if not delta:
            return
        self._current.append(delta)
        if not self._drafts_enabled:
            return
        now = time.monotonic()
        if now - self._last_draft_at < self._interval:
            return
        # не копим очередь черновиков: пока предыдущий черновик в полёте — пропускаем
        if self._draft_task is not None and not self._draft_task.done():
            return
        text = "".join(self._current)
        if not text.strip():
            return
        self._last_draft_at = now
        # черновик отправляется в фоне и не задерживает приём текста от агента
        self._draft_task = asyncio.create_task(self._send_draft(text))
        # даём задаче стартовать, но не ждём сетевой ответ Telegram
        await asyncio.sleep(0)

    async def _send_draft(self, text: str) -> None:
        started = time.monotonic()
        try:
            await self._telegram.send_message_draft(self._chat_id, self._draft_id, text)
            self._draft_started = True
        except AttributeError:
            self._drafts_enabled = False
            log.info("sendMessageDraft недоступен в клиенте Telegram — стриминг черновиком отключён")
        except TelegramError as exc:
            self._drafts_enabled = False
            log.warning("sendMessageDraft не удался (chat_id=%s): %s", self._chat_id, exc)
        except asyncio.CancelledError:
            raise
        finally:
            self.send_sec += time.monotonic() - started

    async def _stop_draft(self) -> None:
        """Отменить/дождаться фоновый черновик перед финальной отправкой текста."""
        task = self._draft_task
        self._draft_task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    def has_pending_text(self) -> bool:
        return bool("".join(self._current).strip())

    async def end_text(self, full_text: str) -> tuple[str | None, str | None]:
        """Финализировать текстовый блок обычным сообщением."""
        text = (full_text or "").strip() or "".join(self._current).strip()
        self._current = []
        self._draft_started = False
        await self._stop_draft()
        if not text:
            return None, None
        started = time.monotonic()
        try:
            message_id = await self._telegram.send_message(self._chat_id, text)
            if isinstance(message_id, int):
                self.last_message_id = message_id
        except TelegramError as exc:
            log.error("Не удалось отправить текст в chat_id=%s: %s", self._chat_id, exc)
            return None, str(exc)
        finally:
            self.send_sec += time.monotonic() - started
        self.texts_sent.append(text)
        return text, None

    async def finalize_partial(self) -> str | None:
        await self._stop_draft()
        if not self.has_pending_text():
            self._current = []
            return None
        text = "".join(self._current).strip()
        self._current = []
        started = time.monotonic()
        try:
            message_id = await self._telegram.send_message(self._chat_id, text)
            if isinstance(message_id, int):
                self.last_message_id = message_id
            self.texts_sent.append(text)
            return text
        except TelegramError as exc:
            log.error("Не удалось отправить прерванный текст в chat_id=%s: %s", self._chat_id, exc)
            return None
        finally:
            self.send_sec += time.monotonic() - started

    # --- изображение ---

    async def send_image(
        self, attachment: Attachment, roots: list[Path], *, description: str | None = None
    ) -> str | None:
        path = resolve_attachment(attachment, roots)
        if path is None:
            return None
        caption = (description if description is not None else attachment.description or "").strip() or None
        started = time.monotonic()
        try:
            await self._telegram.send_photo(self._chat_id, path, caption)
            self.images_sent += 1
            return None
        except TelegramError as exc:
            log.error("Не удалось отправить изображение %s (chat_id=%s): %s", path.name, self._chat_id, exc)
            return str(exc)
        finally:
            self.send_sec += time.monotonic() - started


class MessageWorker:
    """Обработка одного входящего сообщения Telegram.

    Постановкой в ограниченную очередь, dedup и per-chat порядком занимается
    UpdateDispatcher; сюда сообщение попадает уже в контексте worker'а своего чата.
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

    # ------------------------------------------------------------------ обработка

    async def handle_message(self, item: IncomingMessage) -> None:
        record = item.record
        try:
            await self._process_message(item)
        except asyncio.CancelledError:
            await self._finalize_aborted(item, record, "Задача отменена при остановке")
            raise
        except Exception as exc:  # noqa: BLE001 — ошибка одного сообщения не должна ронять диспетчер
            log.exception(
                "Ошибка обработки сообщения (update_id=%s, chat_id=%s)",
                item.update_id, item.chat_id,
            )
            await self._finalize_failed(item, record, exc)

    async def _finalize_aborted(
        self, item: IncomingMessage, record: RequestRecord | None, error: str
    ) -> None:
        if record is None or record.finished_at is not None:
            return
        record.stages.append(
            make_stage("queue", "Задача отменена", 0.0, status="error", error=error)
        )
        try:
            await asyncio.shield(self._finalize(record, status="error", error=error))
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("Не удалось сохранить отменённый запрос %s", record.request_id)

    async def _finalize_failed(
        self, item: IncomingMessage, record: RequestRecord | None, exc: Exception
    ) -> None:
        if record is None or record.finished_at is not None:
            return
        already_replied = any(stage.get("key") == "telegram_send" for stage in record.stages)
        if not already_replied:
            send_started = time.monotonic()
            send_error: str | None = None
            try:
                _, send_error = await self._send_text(item.chat_id, ERROR_REPLY)
            except Exception as send_exc:  # noqa: BLE001
                send_error = str(send_exc)
                log.exception("Не удалось отправить сообщение об ошибке (chat_id=%s)", item.chat_id)
            record.stages.append(
                self._send_stage(time.monotonic() - send_started, send_error)
            )
        detail = f"{type(exc).__name__}: {str(exc)[:300]}"
        record.stages.append(
            make_stage("backend", "Ошибка обработки сообщения", 0.0, status="error", error=detail)
        )
        await self._finalize(record, status="error", error=detail)

    async def _process_message(self, item: IncomingMessage) -> None:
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

        command = parse_command(item.text)
        if command is not None:
            await self._handle_command(item, record, command)
            return

        if item.faq_page is not None:
            await self._handle_faq_page(item, record)
            return

        if item.faq_step is not None:
            if not await self._prepare_faq_step(item, record):
                return

        history, state = await asyncio.to_thread(
            self._store.load_dialog, item.chat_id, self._settings.history_limit
        )
        history = _trim_history_for_agent(history)
        clarification: ClarificationContext | None = None
        if item.clarification_context is not None:
            clarification = ClarificationContext.model_validate(item.clarification_context)
        elif not item.from_callback:
            clarification = await self._cancel_pending_clarifications(item)

        if item.selected_step and item.text.strip():
            # короткая пометка в чате о выбранном шаге (она же сохраняется в историю)
            await self._send_text(item.chat_id, item.text)

        agent_started = time.monotonic()
        streamer = getattr(self._agent, "process_stream", None)
        if callable(streamer):
            await self._handle_streaming(item, history, state, clarification, record, agent_started)
        else:
            await self._handle_legacy(item, history, state, clarification, record, agent_started)

    async def _prepare_faq_step(
        self, item: IncomingMessage, record: RequestRecord | None
    ) -> bool:
        """Превратить кнопку шага FAQ в обычный выбор шага (дальше отвечает LLM)."""
        payload = item.faq_step or {}
        try:
            step_id = int(payload.get("step_id") or 0)
        except (TypeError, ValueError):
            step_id = 0
        method = getattr(self._agent, "faq_step", None)
        try:
            if not callable(method):
                raise AgentClientError("Агент не поддерживает выбор шага")
            step = await method(step_id)
            if isinstance(step, dict):
                step = SelectedStep.model_validate(step)
            if not isinstance(step, SelectedStep):
                raise AgentClientError("Некорректные метаданные шага")
        except Exception as exc:  # noqa: BLE001 — недоступный шаг не должен ронять consumer
            log.warning("FAQ: не удалось открыть шаг %s: %s", step_id, exc)
            send_sec, send_error = await self._send_text(
                item.chat_id,
                "Этот шаг больше недоступен. Задайте вопрос текстом.",
            )
            if record is not None:
                record.agent_sec = 0.0
                record.stages.append(
                    make_stage("rag_agent", "Шаг недоступен", 0.0, status="error", error=str(exc))
                )
                record.stages.append(
                    make_stage("database", "Поиск по документации не выполнялся", 0.0,
                               status="skipped")
                )
                record.stages.append(
                    make_stage("llm", "LLM не вызывалась", 0.0, status="skipped")
                )
                record.stages.append(self._send_stage(send_sec, send_error))
                await self._finalize(
                    record, status="not_found", agent_status="faq_step", error=str(exc)
                )
            return False
        item.selected_step = step.model_dump()
        item.text = _faq_step_note(step)
        if record is not None:
            record.message = item.text
        return True

    async def _handle_faq_page(
        self, item: IncomingMessage, record: RequestRecord | None
    ) -> None:
        """Перелистнуть страницу кнопок шагов готового ответа FAQ (без LLM и агента)."""
        payload = item.faq_page or {}
        try:
            process_id = int(payload.get("process_id") or 0)
            page = int(payload.get("page") or 0)
            exclude_step_id = (
                int(payload["exclude_step_id"])
                if payload.get("exclude_step_id") is not None
                else None
            )
        except (TypeError, ValueError):
            process_id, page, exclude_step_id = 0, 0, None
        stage_subtitle = f"FAQ: страница кнопок {page + 1}"
        agent_started = time.monotonic()
        try:
            method = getattr(self._agent, "faq_page", None)
            if not callable(method):
                raise AgentClientError("Агент не поддерживает страницы FAQ")
            if exclude_step_id is not None:
                page_obj = await method(process_id, page, exclude_step_id)
            else:
                page_obj = await method(process_id, page)
        except Exception as exc:  # noqa: BLE001 — ошибка страницы не должна ронять consumer
            elapsed = time.monotonic() - agent_started
            log.warning("Не удалось получить страницу FAQ: %s", exc)
            if record is not None:
                record.agent_sec = elapsed
                record.stages.append(
                    make_stage("rag_agent", "Ошибка получения страницы FAQ", elapsed,
                               status="error", error=str(exc))
                )
                record.stages.append(
                    make_stage("database", "Поиск по документации не выполнялся", 0.0,
                               status="skipped")
                )
                record.stages.append(
                    make_stage("llm", "LLM не вызывалась", 0.0, status="skipped")
                )
                record.stages.append(self._send_stage(0.0, None))
                await self._finalize(
                    record, status="error", agent_status="faq_buttons", error=str(exc)
                )
            return
        agent_sec = time.monotonic() - agent_started
        keyboard = _faq_keyboard(list(page_obj.buttons))
        send_started = time.monotonic()
        send_error: str | None = None
        if item.callback_message_id is not None:
            try:
                await self._telegram.edit_message_reply_markup(
                    item.chat_id, item.callback_message_id, keyboard
                )
            except (TelegramError, AttributeError) as exc:
                send_error = str(exc)
                log.warning(
                    "Не удалось обновить кнопки FAQ у сообщения %s: %s",
                    item.callback_message_id, exc,
                )
        elif keyboard["inline_keyboard"]:
            try:
                await self._telegram.send_message(
                    item.chat_id, "Выберите нужный шаг:", reply_markup=keyboard
                )
            except TelegramError as exc:
                send_error = str(exc)
        send_sec = time.monotonic() - send_started
        if record is not None:
            record.agent_sec = agent_sec
            record.attachments_count = 0
            record.stages.append(make_stage("rag_agent", stage_subtitle, agent_sec))
            record.stages.append(
                make_stage("database", "Поиск по документации не выполнялся", 0.0,
                           status="skipped")
            )
            record.stages.append(make_stage("llm", "LLM не вызывалась", 0.0, status="skipped"))
            record.stages.append(self._send_stage(send_sec, send_error))
            await self._finalize(
                record,
                status="error" if send_error else "success",
                agent_status="faq_buttons",
                error=send_error,
            )

    async def _handle_command(
        self, item: IncomingMessage, record: RequestRecord | None, command: str
    ) -> None:
        """Обработать служебную команду без вызова RAG-агента.

        Команда проходит через очередь (порядок сообщений сохраняется) и попадает
        в request_log для админ-панели, но не сохраняется в историю диалога.
        """
        if not item.from_callback:
            await self._cancel_pending_clarifications(item)

        clear_error: str | None = None
        if command == "clearcontext":
            clear = getattr(self._store, "clear_dialog", None)
            if clear is None:
                clear_error = "хранилище не поддерживает очистку истории"
            else:
                try:
                    cleared = await asyncio.to_thread(clear, item.chat_id)
                    log.info("Контекст диалога очищен chat_id=%s (сообщений: %s)", item.chat_id, cleared)
                except Exception as exc:  # noqa: BLE001 — ошибка БД не должна ронять consumer
                    log.exception("Не удалось очистить контекст chat_id=%s", item.chat_id)
                    clear_error = str(exc)
            reply = CLEAR_CONTEXT_ERROR_REPLY if clear_error else CLEAR_CONTEXT_REPLY
        else:
            reply = START_REPLY

        send_sec, send_error = await self._send_text(item.chat_id, reply)
        error = clear_error or send_error
        if record is not None:
            record.attachments_count = 0
            record.stages.append(self._send_stage(send_sec, send_error))
            await self._finalize(
                record,
                status="error" if error else "success",
                agent_status="command",
                error=error,
            )

    async def _cancel_pending_clarifications(
        self, item: IncomingMessage
    ) -> ClarificationContext | None:
        """Новое текстовое сообщение отменяет ожидающее уточнение темы (и его клавиатуру)."""
        cancel = getattr(self._store, "cancel_pending_clarifications", None)
        if cancel is None:
            return None
        try:
            rows = await asyncio.to_thread(cancel, item.chat_id)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось отменить ожидающие уточнения chat_id=%s", item.chat_id)
            return None
        if not rows:
            return None
        for row in rows:
            message_id = row.get("message_id")
            if isinstance(message_id, int):
                try:
                    await self._telegram.edit_message_reply_markup(item.chat_id, message_id, None)
                except Exception as exc:  # noqa: BLE001 — клавиатура может быть уже недоступна
                    log.warning("Не удалось убрать клавиатуру у сообщения %s: %s", message_id, exc)
        latest = rows[0]
        options: list[TopicOption] = []
        for option in latest.get("topic_options") or []:
            if isinstance(option, dict):
                try:
                    options.append(TopicOption.model_validate(option))
                except Exception:  # noqa: BLE001
                    continue
        original = str(latest.get("original_message") or item.text)
        log.info("Ожидающее уточнение chat_id=%s отменено новым сообщением", item.chat_id)
        return ClarificationContext(
            original_message=original,
            clarification_message=latest.get("clarification_message"),
            topic_options=options,
        )

    async def _handle_streaming(
        self,
        item: IncomingMessage,
        history: list[Message],
        state: dict[str, Any],
        clarification: ClarificationContext | None,
        record: RequestRecord | None,
        agent_started: float,
    ) -> None:
        sender = BlockSender(self._settings, self._telegram, item.chat_id, item.chat_type)
        result: AgentResult | None = None
        send_error: str | None = None
        try:
            async for event in self._agent.process_stream(
                item.text, history, state,
                selected_topic=item.selected_topic,
                selected_step=item.selected_step,
                clarification=clarification,
                request_id=record.request_id if record is not None else None,
                faq_id=item.faq_id,
            ):
                kind = event.get("type")
                if kind == "note":
                    note_text = str(event.get("text") or "").strip()
                    if note_text:
                        item.text = note_text
                        if record is not None:
                            record.message = note_text
                        await self._send_text(item.chat_id, note_text)
                elif kind == "text_start":
                    sender.begin_text()
                elif kind == "text_delta":
                    await sender.push_text(str(event.get("text") or ""))
                elif kind == "text_end":
                    _, err = await sender.end_text(str(event.get("text") or ""))
                    if err:
                        send_error = send_error or err
                elif kind == "image":
                    attachment = Attachment(
                        type="image",
                        path=str(event.get("path") or ""),
                        description=event.get("description"),
                    )
                    err = await sender.send_image(
                        attachment, self._roots, description=event.get("description")
                    )
                    if err:
                        send_error = send_error or err
                elif kind == "result":
                    payload = event.get("result")
                    if isinstance(payload, AgentResult):
                        result = payload
                    elif payload is not None:
                        result = AgentResult.model_validate(payload)
        except AgentClientError as exc:
            await self._fail_agent(
                item, record, time.monotonic() - agent_started, str(exc), sender,
            )
            return
        except Exception as exc:  # noqa: BLE001 — любая ошибка обработки не должна ронять consumer
            log.exception("Ошибка обработки потока агента (update_id=%s)", item.update_id)
            await self._fail_agent(
                item, record, time.monotonic() - agent_started,
                f"Ошибка обработки ответа агента: {type(exc).__name__}", sender,
            )
            return
        finally:
            # При отмене задачи (shutdown) не оставляем фоновую отправку черновика.
            try:
                await sender._stop_draft()
            except Exception:  # noqa: BLE001
                pass

        agent_sec = time.monotonic() - agent_started
        if result is None:
            await self._fail_agent(
                item, record, agent_sec, "Агент завершил работу без результата", sender,
            )
            return
        if result.faq_note and not item.text.strip():
            # запасной путь для потоков без события note (например, заглушки)
            item.text = result.faq_note
            if record is not None:
                record.message = result.faq_note
            await self._send_text(item.chat_id, result.faq_note)
        await sender.finalize_partial()
        await self._finish_result(
            item, record, result, agent_sec, sender.texts_sent, sender, send_error,
            send_attachments=True,  # картинки уже отправлены событиями потока; attachments — документы
        )

    async def _handle_legacy(
        self,
        item: IncomingMessage,
        history: list[Message],
        state: dict[str, Any],
        clarification: ClarificationContext | None,
        record: RequestRecord | None,
        agent_started: float,
    ) -> None:
        """Совместимость с клиентами без process_stream (старый агент/заглушки)."""
        sender = BlockSender(self._settings, self._telegram, item.chat_id, item.chat_type)
        try:
            result = await self._agent.process(
                item.text, history, state,
                selected_topic=item.selected_topic,
                selected_step=item.selected_step,
                clarification=clarification,
                request_id=record.request_id if record is not None else None,
                faq_id=item.faq_id,
            )
        except AgentClientError as exc:
            await self._fail_agent(
                item, record, time.monotonic() - agent_started, str(exc), sender,
            )
            return
        agent_sec = time.monotonic() - agent_started
        send_error: str | None = None
        texts: list[str] = []
        if result.faq_note and not item.text.strip():
            item.text = result.faq_note
            if record is not None:
                record.message = result.faq_note
            await self._send_text(item.chat_id, result.faq_note)
        if result.content:
            for block in result.content:
                if isinstance(block, TextBlock):
                    _, err = await sender.end_text(block.content)
                    if err:
                        send_error = send_error or err
                    else:
                        texts.append(block.content)
                elif isinstance(block, ImageBlock):
                    asset = next((img for img in result.images if img.image_id == block.image_id), None)
                    if asset is None:
                        continue
                    attachment = Attachment(type="image", path=asset.path, description=asset.description)
                    err = await sender.send_image(attachment, self._roots)
                    if err:
                        send_error = send_error or err
        elif result.status != "clarification":
            _, err = await sender.end_text(result.message)
            if err:
                send_error = send_error or err
            else:
                texts.append(result.message)
        await self._finish_result(
            item, record, result, agent_sec, texts, sender, send_error, send_attachments=True
        )

    async def _fail_agent(
        self,
        item: IncomingMessage,
        record: RequestRecord | None,
        agent_sec: float,
        error: str,
        sender: BlockSender,
    ) -> None:
        log.error("Агент не ответил (update_id=%s): %s", item.update_id, error)
        if record is not None:
            record.agent_sec = agent_sec
            record.stages.append(
                make_stage("rag_agent", "Ошибка обращения к RAG Agent", agent_sec,
                           status="error", error=error)
            )
        partial = await sender.finalize_partial()
        send_error = error
        if partial is None:
            _, text_error = await self._send_text(item.chat_id, ERROR_REPLY)
            if text_error:
                send_error = text_error
        if record is not None:
            record.stages.append(self._send_stage(sender.send_sec, send_error))
            await self._finalize(record, status="error", error=error)

    async def _finish_result(
        self,
        item: IncomingMessage,
        record: RequestRecord | None,
        result: AgentResult,
        agent_sec: float,
        texts_sent: list[str],
        sender: BlockSender,
        send_error: str | None,
        *,
        send_attachments: bool = True,
    ) -> None:
        if record is not None:
            record.agent_sec = agent_sec
            routing = getattr(result, "routing", None)
            if routing is not None:
                record.routing = routing.model_dump()
            reason = getattr(routing, "reason", None)
            if reason == "invalid":
                subtitle = "Сообщение отклонено валидатором"
            elif reason == "direct_response":
                subtitle = "Готовый ответ (правило обработки сообщений)"
            elif reason == "faq":
                subtitle = "Ответ из FAQ"
            else:
                subtitle = "SearchPlan сформирован · ответ получен"
            record.stages.append(
                make_stage(
                    "rag_agent", subtitle, agent_sec,
                    started_at=record.started_at, finished_at=utcnow(),
                )
            )
            self._add_metrics_stages(record, result)

        assistant_text = result.message or "\n\n".join(texts_sent)
        send_started = time.monotonic()
        attachments_count = sender.images_sent

        if result.status == "clarification":
            error, options = await self._send_clarification(item, result)
            if error:
                send_error = send_error or error
        elif result.status == "not_found":
            if result.message.strip():
                _, err = await self._send_text(item.chat_id, result.message)
                if err:
                    send_error = send_error or err
        else:
            if not texts_sent and result.message.strip():
                _, err = await self._send_text(item.chat_id, result.message)
                if err:
                    send_error = send_error or err
            if send_attachments and result.attachments:
                doc_errors = await self._send_attachments(item.chat_id, list(result.attachments))
                attachments_count += max(0, len(result.attachments) - len(doc_errors))
                if doc_errors:
                    send_error = send_error or doc_errors[0]
            if result.faq_buttons:
                keyboard = _faq_keyboard(list(result.faq_buttons))
                if keyboard["inline_keyboard"]:
                    try:
                        if sender.last_message_id is not None:
                            await self._telegram.edit_message_reply_markup(
                                item.chat_id, sender.last_message_id, keyboard
                            )
                        else:
                            await self._telegram.send_message(
                                item.chat_id, "Выберите нужный шаг:", reply_markup=keyboard
                            )
                    except (TelegramError, AttributeError) as exc:
                        log.warning("Не удалось прикрепить кнопки FAQ к ответу: %s", exc)
                        send_error = send_error or str(exc)
            if result.follow_up_options or result.follow_up_steps:
                error, _ = await self._send_clarification(
                    item, result, attach_to_message_id=sender.last_message_id
                )
                if error:
                    send_error = send_error or error

        # сохраняем диалог: сбой Telegram не должен терять историю и state.
        # Для ответа шага FAQ пометка «Вы выбрали шаг …» сохраняется как сообщение user.
        user_text = item.text.strip()
        if item.from_callback and not (item.faq_id is not None and user_text):
            await asyncio.to_thread(
                self._store.save_assistant, item.chat_id, assistant_text, result.state.to_dict()
            )
        else:
            await asyncio.to_thread(
                self._store.save_turn,
                item.chat_id,
                user_text or item.text,
                assistant_text,
                result.state.to_dict(),
            )

        send_sec = sender.send_sec + (time.monotonic() - send_started)
        if record is not None:
            record.attachments_count = attachments_count
            record.stages.append(self._send_stage(send_sec, send_error))
            status = "not_found" if result.status == "not_found" else "success"
            await self._finalize(record, status=status, agent_status=result.status, error=send_error)

    async def _send_clarification(
        self, item: IncomingMessage, result: AgentResult, *,
        attach_to_message_id: int | None = None,
    ) -> tuple[str | None, int]:
        """Отправить уточняющий вопрос с inline-кнопками и сохранить ожидание выбора.

        Кнопки могут быть темами-процессами (LLM №1, process_id заполнен) или вариантами
        продолжения обычным текстом (LLM №2, process_id=None).
        """
        options = list(result.topic_options)
        if not options and result.follow_up_steps:
            options = [
                TopicOption(
                    process_id=None,
                    title=step.title,
                    step_process_id=step.process_id,
                    step_order=step.order_number,
                )
                for step in result.follow_up_steps
                if isinstance(step.title, str) and step.title.strip()
            ]
        if not options and result.follow_up_options:
            options = [
                TopicOption(process_id=None, title=title)
                for title in result.follow_up_options
                if isinstance(title, str) and title.strip()
            ]
        clarification_id = uuid.uuid4().hex[:8]
        option_payload = [option.model_dump(exclude_none=True) for option in options]
        keyboard: dict[str, Any] | None = None
        if options:
            keyboard = clarification_keyboard(clarification_id, option_payload, page=0)
        created = False
        create = getattr(self._store, "create_clarification", None)
        if options and create is not None:
            try:
                await asyncio.to_thread(
                    create,
                    clarification_id,
                    item.chat_id,
                    None,
                    item.text,
                    result.message,
                    option_payload,
                )
                created = True
            except Exception:  # noqa: BLE001
                log.exception("Не удалось сохранить ожидающее уточнение chat_id=%s", item.chat_id)
        if attach_to_message_id is not None:
            # ответ уже отправлен (status=success): добавляем кнопки к последнему сообщению
            try:
                await self._telegram.edit_message_reply_markup(
                    item.chat_id, attach_to_message_id, keyboard
                )
                message_id = attach_to_message_id
            except (TelegramError, AttributeError) as exc:
                log.warning(
                    "Не удалось добавить кнопки к сообщению %s: %s", attach_to_message_id, exc
                )
                if created:
                    cancel = getattr(self._store, "cancel_clarification", None)
                    if cancel is not None:
                        try:
                            await asyncio.to_thread(cancel, clarification_id)
                        except Exception:  # noqa: BLE001
                            log.exception("Не удалось отменить уточнение %s", clarification_id)
                return str(exc), len(options)
        else:
            try:
                message_id = await self._telegram.send_message(
                    item.chat_id, result.message, reply_markup=keyboard
                )
            except TelegramError as exc:
                log.error("Не удалось отправить уточнение в chat_id=%s: %s", item.chat_id, exc)
                if created:
                    cancel = getattr(self._store, "cancel_clarification", None)
                    if cancel is not None:
                        try:
                            await asyncio.to_thread(cancel, clarification_id)
                        except Exception:  # noqa: BLE001
                            log.exception("Не удалось отменить уточнение %s", clarification_id)
                return str(exc), len(options)
        if created and isinstance(message_id, int):
            setter = getattr(self._store, "set_clarification_message_id", None)
            if setter is not None:
                try:
                    await asyncio.to_thread(setter, clarification_id, message_id)
                except Exception:  # noqa: BLE001
                    log.exception("Не удалось сохранить message_id уточнения %s", clarification_id)
        return None, len(options)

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
        if record.finished_at is not None:
            return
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


__all__ = [
    "BlockSender",
    "IncomingMessage",
    "MessageWorker",
    "ERROR_REPLY",
    "Message",
    "clarification_keyboard",
]
