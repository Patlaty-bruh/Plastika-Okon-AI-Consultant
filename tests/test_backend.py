"""Тесты Backend-сервиса (Telegram Long Polling → очередь → агент) с заглушками Telegram, агента и хранилища.

Запуск:  .venv\\Scripts\\python tests\\test_backend.py

Сценарии:
  1.  На старте активный webhook удаляется один раз (deleteWebhook), при каждом сообщении — нет.
  2.  Если webhook не установлен — deleteWebhook не вызывается.
  3.  Сообщение от постороннего chat_id/user_id не ставится в очередь; разрешённый user в другом чате — обрабатывается.
  4.  Текстовое сообщение из polling попадает в очередь, агент отвечает, текст и вложения отправлены, история и state сохранены.
  5.  Повторная доставка update_id — обрабатывается один раз.
  6.  Неподдерживаемый тип сообщения (без текста) — вежливый ответ, polling продолжается.
  7.  Второе сообщение получает историю (последние 20) и state первого.
  8.  Три сообщения обрабатываются строго последовательно (без наложения).
  9.  Вложения: несуществующий файл, путь вне базы знаний, недопустимое расширение — отклонены.
  10. Ошибка отправки одного вложения не мешает остальным и не останавливает consumer.
  11. Ошибка агента — пользователю ERROR_REPLY, polling и consumer продолжают работу.
  12. Переполнение очереди — polling продолжается, offset двигается дальше.
  13. Ошибка getUpdates — poller повторяет запрос и продолжает работу.
  14. offset подтверждает полученные обновления (update_id + 1).
  15. При остановке приложения poller завершается (запросы getUpdates прекращаются).
  16. TELEGRAM_POLLING_ENABLED=false — polling не запускается.
  17. AgentClient: валидный ответ → AgentResult; битый ответ → AgentClientError.
  18. healthcheck backend'а.
  19. Хранилище диалогов в PostgreSQL (если БД доступна): state и история переживают «перезапуск».
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent.schemas import (  # noqa: E402
    AgentResponse, AgentResult, AgentState, Attachment, CurrentTopic, FaqButton,
    FaqPage, Message, SelectedStep, StepOption, TopicOption,
)
from backend.app.config import BackendSettings  # noqa: E402
from backend.app.main import create_app  # noqa: E402
from backend.app.services.agent_client import AgentClient, AgentClientError  # noqa: E402
from backend.app.services.dispatcher import (  # noqa: E402
    SUBMIT_ACCEPTED, SUBMIT_OVERFLOW, UpdateDeduper, UpdateDispatcher,
)
from backend.app.services.polling import UNSUPPORTED_REPLY  # noqa: E402
from backend.app.services.telegram import TelegramError  # noqa: E402
from backend.app.services.worker import (  # noqa: E402
    CLEAR_CONTEXT_REPLY, ERROR_REPLY, START_REPLY, BlockSender,
)

TESTS = []
CHAT_ID = 42
USER_ID = 42


def test(func):
    TESTS.append(func)
    return func


# ---------- заглушки ----------


class FakeStore:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str, str]] = []
        self.archived_messages: list[tuple[int, str, str]] = []
        self.states: dict[int, dict] = {}
        self.updates: set[int] = set()
        self.schema_inits = 0
        self.clarifications: dict[str, dict] = {}
        self.clarification_seq = 0

    def init_schema(self) -> None:
        self.schema_inits += 1

    def register_update(self, update_id: int) -> bool:
        if update_id in self.updates:
            return False
        self.updates.add(update_id)
        return True

    def load_dialog(self, chat_id: int, limit: int):
        history = [
            Message(role=role, content=content)
            for cid, role, content in self.messages if cid == chat_id
        ][-limit:]
        return history, copy.deepcopy(self.states.get(chat_id, {}))

    def save_turn(self, chat_id: int, user_message: str, assistant_message: str, state: dict) -> None:
        self.messages.append((chat_id, "user", user_message))
        self.messages.append((chat_id, "assistant", assistant_message))
        self.states[chat_id] = copy.deepcopy(state)

    def save_assistant(self, chat_id: int, assistant_message: str, state: dict) -> None:
        self.messages.append((chat_id, "assistant", assistant_message))
        self.states[chat_id] = copy.deepcopy(state)

    def clear_dialog(self, chat_id: int) -> int:
        kept: list[tuple[int, str, str]] = []
        cleared = 0
        for row in self.messages:
            if row[0] == chat_id:
                self.archived_messages.append(row)
                cleared += 1
            else:
                kept.append(row)
        self.messages = kept
        self.states[chat_id] = {}
        for row in self.clarifications.values():
            if row["chat_id"] == chat_id and row["status"] == "active":
                row["status"] = "cancelled"
        return cleared

    # --- ожидающие уточнения ---

    def create_clarification(self, cid, chat_id, message_id, original, clarification, options):
        self.clarifications[cid] = {
            "id": cid, "chat_id": chat_id, "message_id": message_id,
            "original_message": original, "clarification_message": clarification,
            "topic_options": copy.deepcopy(options), "status": "active", "created_at": 0,
        }
        self.clarification_seq += 1
        self.clarifications[cid]["created_at"] = self.clarification_seq

    def set_clarification_message_id(self, cid, message_id):
        if cid in self.clarifications:
            self.clarifications[cid]["message_id"] = message_id

    def cancel_clarification(self, cid):
        row = self.clarifications.get(cid)
        if row and row["status"] == "active":
            row["status"] = "cancelled"

    def cancel_pending_clarifications(self, chat_id):
        rows = [
            r for r in self.clarifications.values()
            if r["chat_id"] == chat_id and r["status"] == "active"
        ]
        for r in rows:
            r["status"] = "cancelled"
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return [copy.deepcopy(r) for r in rows]

    def get_clarification(self, cid, chat_id):
        row = self.clarifications.get(cid)
        if not row or row["chat_id"] != chat_id or row["status"] != "active":
            return None
        return copy.deepcopy(row)

    def consume_clarification(self, cid, chat_id):
        row = self.clarifications.get(cid)
        if not row or row["chat_id"] != chat_id or row["status"] != "active":
            return None
        row["status"] = "consumed"
        return copy.deepcopy(row)


class FakeTelegram:
    """Заглушка Telegram Bot API: отдаёт заранее заданные пачки обновлений getUpdates."""

    def __init__(
        self,
        batches: list[list[dict]] | None = None,
        *,
        webhook_url: str = "",
        fail_on: str | None = None,
        fail_updates: int = 0,
    ) -> None:
        self.sent: list[tuple] = []
        self.fail_on = fail_on
        self.batches: list[list[dict]] = list(batches or [])
        self.webhook_url = webhook_url
        self.webhook_info_calls = 0
        self.deleted_webhooks = 0
        self.offsets: list[int | None] = []
        self.fail_updates = fail_updates
        self._message_id = 1000
        self.drafts: list[tuple] = []
        self.markups_removed: list[tuple] = []
        self.edited_markups: list[tuple] = []
        self.callback_answers: list[tuple] = []
        self.sent_markup: list[tuple] = []
        self.fail_drafts = False
        self.draft_supported = True
        self.draft_delay = 0.0
        self.markup_delay = 0.0
        self.callback_delay = 0.0
        self.markup_span: tuple[float, float] | None = None
        self.callback_span: tuple[float, float] | None = None

    async def get_webhook_info(self) -> dict:
        self.webhook_info_calls += 1
        return {"url": self.webhook_url}

    async def delete_webhook(self) -> dict:
        self.deleted_webhooks += 1
        self.webhook_url = ""
        return True

    async def get_updates(self, offset: int | None, timeout: int) -> list[dict]:
        self.offsets.append(offset)
        if self.fail_updates > 0:
            self.fail_updates -= 1
            raise TelegramError("Telegram getUpdates: сеть недоступна (ConnectError)")
        if self.batches:
            return self.batches.pop(0)
        await asyncio.sleep(0.01)
        return []

    async def send_message(self, chat_id: int, text: str, *, reply_markup=None) -> int | None:
        self._message_id += 1
        self.sent.append(("message", chat_id, text))
        if reply_markup is not None:
            self.sent_markup.append((chat_id, self._message_id, reply_markup))
        return self._message_id

    async def send_message_draft(self, chat_id: int, draft_id: int, text: str) -> None:
        if not self.draft_supported:
            raise AttributeError("sendMessageDraft")
        if self.fail_drafts:
            raise TelegramError("Telegram sendMessageDraft: Bad Request")
        if self.draft_delay:
            await asyncio.sleep(self.draft_delay)
        self.drafts.append((chat_id, draft_id, text))

    async def edit_message_reply_markup(self, chat_id: int, message_id: int, reply_markup=None) -> None:
        started = time.monotonic()
        if self.markup_delay:
            await asyncio.sleep(self.markup_delay)
        self.markups_removed.append((chat_id, message_id))
        if reply_markup is not None:
            self.edited_markups.append((chat_id, message_id, reply_markup))
        self.markup_span = (started, time.monotonic())

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> None:
        started = time.monotonic()
        if self.callback_delay:
            await asyncio.sleep(self.callback_delay)
        self.callback_answers.append((callback_query_id, text))
        self.callback_span = (started, time.monotonic())

    async def send_photo(self, chat_id: int, file_path: Path, caption: str | None = None) -> None:
        self._maybe_fail(file_path)
        self.sent.append(("photo", chat_id, file_path.name, caption))

    async def send_document(self, chat_id: int, file_path: Path, caption: str | None = None) -> None:
        self._maybe_fail(file_path)
        self.sent.append(("document", chat_id, file_path.name, caption))

    def _maybe_fail(self, file_path: Path) -> None:
        if self.fail_on and file_path.name == self.fail_on:
            raise TelegramError("Telegram sendPhoto: Bad Request")

    async def aclose(self) -> None:
        return None


class FakeAgent:
    def __init__(self, handler=None, *, delay: float = 0.0) -> None:
        self.calls: list[tuple[str, list[Message], dict]] = []
        self.started: list[float] = []
        self.finished: list[float] = []
        self._handler = handler
        self._delay = delay
        self.extra_calls: list[dict] = []

    async def process(
        self, message: str, history: list[Message], state: dict, *,
        selected_topic=None, selected_step=None, clarification=None, request_id=None,
        faq_id=None,
    ) -> AgentResult:
        self.started.append(time.monotonic())
        self.calls.append((message, list(history), copy.deepcopy(state)))
        self.extra_calls.append({
            "selected_topic": selected_topic,
            "selected_step": selected_step,
            "clarification": clarification,
            "request_id": request_id,
            "faq_id": faq_id,
        })
        if self._delay:
            await asyncio.sleep(self._delay)
        self.finished.append(time.monotonic())
        if self._handler is not None:
            return self._handler(message, history, state)
        return AgentResult(status="success", message=f"Ответ на: {message}")

    async def aclose(self) -> None:
        return None


# ---------- вспомогательные функции ----------


def _update(
    update_id: int,
    text: str | None = "вопрос",
    chat_id: int = CHAT_ID,
    user_id: int = USER_ID,
) -> dict:
    message: dict = {"chat": {"id": chat_id}, "from": {"id": user_id}}
    if text is not None:
        message["text"] = text
    else:
        message["photo"] = [{"file_id": "photo-1"}]
    return {"update_id": update_id, "message": message}


def _settings(tmp: Path, **overrides) -> BackendSettings:
    docs = tmp / "docs"
    images = tmp / "images"
    docs.mkdir(exist_ok=True)
    images.mkdir(exist_ok=True)
    values = dict(
        telegram_bot_token="123:token",
        allowed_chat_id=str(CHAT_ID),
        knowledge_base_path=docs,
        images_path=images,
        queue_maxsize=100,
        telegram_polling_enabled=True,
        telegram_poll_timeout_seconds=1,
        telegram_poll_retry_seconds=0.01,
    )
    values.update(overrides)
    return BackendSettings(**values)


def _wait_until(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Не дождались выполнения условия за отведённое время")


def _make_files(tmp: Path) -> dict[str, Path]:
    docs, images = tmp / "docs", tmp / "images"
    docs.mkdir(parents=True, exist_ok=True)
    images.mkdir(parents=True, exist_ok=True)
    files = {
        "doc": docs / "Инструкция.docx",
        "image": images / "step_01.png",
        "pdf": docs / "Схема.pdf",
        "txt": docs / "readme.txt",
    }
    files["doc"].write_bytes(b"docx")
    files["image"].write_bytes(b"png")
    files["pdf"].write_bytes(b"pdf")
    files["txt"].write_text("txt", encoding="utf-8")
    outside = tmp / "outside.png"
    outside.write_bytes(b"png")
    files["outside"] = outside
    return files


def _run_polling(settings: BackendSettings, telegram: FakeTelegram, store: FakeStore, agent: FakeAgent):
    """Запустить приложение с polling в TestClient и вернуть его как контекстный менеджер."""
    app = create_app(settings, store=store, telegram=telegram, agent=agent)
    return app


# ---------- тесты ----------


@test
def webhook_removed_once_on_start() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, agent = FakeStore(), FakeAgent()
        telegram = FakeTelegram(
            [[_update(1, "первый")]], webhook_url="https://old.example.com/telegram/webhook"
        )
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(telegram.sent) >= 1)
            client.get("/health")
        assert telegram.deleted_webhooks == 1, telegram.deleted_webhooks
        assert telegram.webhook_info_calls == 1, telegram.webhook_info_calls
        assert agent.calls and agent.calls[0][0] == "первый"


@test
def webhook_absent_is_not_deleted() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, agent = FakeStore(), FakeAgent()
        telegram = FakeTelegram(webhook_url="")
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: telegram.webhook_info_calls >= 1)
            client.get("/health")
        assert telegram.deleted_webhooks == 0, telegram.deleted_webhooks
        assert telegram.webhook_info_calls == 1


@test
def stranger_chat_and_user_are_ignored() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, telegram, agent = FakeStore(), FakeTelegram(), FakeAgent()
        telegram.batches = [
            [
                _update(1, "чужой чат", chat_id=999, user_id=999),
                _update(2, "чужой юзер", chat_id=-100500, user_id=777),
                _update(3, "разрешённый юзер в группе", chat_id=-100500, user_id=CHAT_ID),
            ]
        ]
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(telegram.sent) >= 1)
            client.get("/health")
            _wait_until(lambda: telegram.offsets and telegram.offsets[-1] is not None and telegram.offsets[-1] >= 4)
        assert len(agent.calls) == 1, agent.calls
        assert agent.calls[0][0] == "разрешённый юзер в группе"
        assert telegram.sent == [("message", -100500, "Ответ на: разрешённый юзер в группе")]
        assert 3 in store.updates and 1 not in store.updates and 2 not in store.updates


@test
def text_message_from_polling_reaches_agent_and_sends_attachments() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        files = _make_files(tmp_path)
        result = AgentResult(
            status="success",
            message="Ответ с вложениями",
            attachments=[
                Attachment(type="image", path=str(files["image"]), description="Шаг 1"),
                Attachment(type="file", path=str(files["doc"]), description="Инструкция"),
            ],
            state=AgentState(current_topic=CurrentTopic(title="Оформление производства", process_id=15)),
        )
        store, telegram = FakeStore(), FakeTelegram([[_update(1, "Как оформить?")]])
        agent = FakeAgent(lambda m, h, s: result)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(telegram.sent) >= 3)
            client.get("/health")
        assert telegram.sent[0] == ("message", CHAT_ID, "Ответ с вложениями")
        assert telegram.sent[1] == ("photo", CHAT_ID, "step_01.png", "Шаг 1")
        assert telegram.sent[2] == ("document", CHAT_ID, "Инструкция.docx", "Инструкция")
        assert store.messages == [
            (CHAT_ID, "user", "Как оформить?"),
            (CHAT_ID, "assistant", "Ответ с вложениями"),
        ]
        assert store.states[CHAT_ID]["current_topic"]["process_id"] == 15
        assert store.schema_inits == 1


@test
def duplicate_update_id_is_processed_once() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, agent = FakeStore(), FakeAgent()
        telegram = FakeTelegram([[_update(7)], [_update(7)], [_update(7)]])
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(telegram.sent) >= 1)
            _wait_until(lambda: telegram.offsets and telegram.offsets[-1] == 8)
            time.sleep(0.1)
            client.get("/health")
        assert len(agent.calls) == 1, agent.calls
        assert store.messages.count((CHAT_ID, "user", "вопрос")) == 1


@test
def unsupported_message_type_gets_reply_and_polling_continues() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, agent = FakeStore(), FakeAgent()
        telegram = FakeTelegram(
            [[_update(1, text=None), _update(2, "текстовый вопрос")]]
        )
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(telegram.sent) >= 2)
            client.get("/health")
        assert telegram.sent[0] == ("message", CHAT_ID, UNSUPPORTED_REPLY)
        assert telegram.sent[1] == ("message", CHAT_ID, "Ответ на: текстовый вопрос")
        assert [c[0] for c in agent.calls] == ["текстовый вопрос"]
        assert 1 in store.updates and 2 in store.updates


@test
def second_message_receives_history_and_state() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        first_result = AgentResult(
            status="clarification", message="Уточните, пожалуйста",
            state=AgentState(current_topic=CurrentTopic(title="Оформление производства", process_id=15)),
        )
        store, telegram = FakeStore(), FakeTelegram([[_update(1, "первый вопрос")], [_update(2, "второй вопрос")]])
        agent = FakeAgent(lambda m, h, s: first_result)
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(agent.calls) >= 2)
            client.get("/health")
        assert agent.calls[0][2] == {}, agent.calls[0][2]
        history, state = agent.calls[1][1], agent.calls[1][2]
        assert [(m.role, m.content) for m in history] == [
            ("user", "первый вопрос"), ("assistant", "Уточните, пожалуйста"),
        ], history
        assert state["current_topic"] == {"title": "Оформление производства", "process_id": 15}


@test
def messages_processed_strictly_sequentially() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "вопрос 1"), _update(2, "вопрос 2"), _update(3, "вопрос 3")]])
        agent = FakeAgent(lambda m, h, s: AgentResult(status="success", message="ok"), delay=0.15)
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(telegram.sent) >= 3, timeout=15)
            client.get("/health")
        assert [c[0] for c in agent.calls] == ["вопрос 1", "вопрос 2", "вопрос 3"]
        for prev, nxt in zip(agent.finished, agent.started[1:]):
            assert nxt >= prev, "второе сообщение началось до завершения первого"
        assert len(telegram.sent) == 3


@test
def unsafe_attachments_are_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        files = _make_files(tmp_path)
        result = AgentResult(
            status="success",
            message="Ответ",
            attachments=[
                Attachment(type="image", path=str(files["outside"])),           # вне базы знаний
                Attachment(type="image", path=str(tmp_path / "docs" / ".." / "outside.png")),  # обход через ..
                Attachment(type="image", path=str(files["image"] / ".." / ".." / "outside.png")),
                Attachment(type="image", path=str(tmp_path / "images" / "нет.png")),  # не существует
                Attachment(type="file", path=str(files["txt"])),                # недопустимое расширение
                Attachment(type="file", path="docs/Инструкция.docx"),           # относительный путь
                Attachment(type="file", path=str(files["pdf"])),                # валидный
            ],
        )
        store, telegram = FakeStore(), FakeTelegram([[_update(1)]])
        app = _run_polling(_settings(tmp_path), telegram, store, FakeAgent(lambda m, h, s: result))
        with TestClient(app) as client:
            _wait_until(lambda: any(item[0] in ("photo", "document") for item in telegram.sent))
            time.sleep(0.1)
            client.get("/health")
        attachments_sent = [item for item in telegram.sent if item[0] in ("photo", "document")]
        assert attachments_sent == [("document", CHAT_ID, "Схема.pdf", None)], attachments_sent


@test
def attachment_error_does_not_stop_others_and_consumer() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        files = _make_files(tmp_path)
        result = AgentResult(
            status="success", message="Ответ",
            attachments=[
                Attachment(type="image", path=str(files["image"])),
                Attachment(type="file", path=str(files["doc"])),
            ],
        )
        store, telegram = FakeStore(), FakeTelegram(
            [[_update(1, "первый")], [_update(2, "второй")]], fail_on="step_01.png"
        )
        app = _run_polling(_settings(tmp_path), telegram, store, FakeAgent(lambda m, h, s: result))
        with TestClient(app) as client:
            _wait_until(lambda: sum(1 for item in telegram.sent if item[0] == "message") >= 2)
            client.get("/health")
        kinds = [item[0] for item in telegram.sent]
        assert kinds.count("message") == 2, kinds
        assert kinds.count("document") == 2, kinds


@test
def agent_error_sends_error_reply_and_continues() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        class FailingOnce(FakeAgent):
            async def process(self, message, history, state, **kwargs):
                if message == "сбой":
                    raise AgentClientError("агент недоступен")
                return await super().process(message, history, state, **kwargs)

        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "сбой")], [_update(2, "нормальный")]])
        app = _run_polling(_settings(tmp_path), telegram, store, FailingOnce())
        with TestClient(app) as client:
            _wait_until(lambda: sum(1 for item in telegram.sent if item[0] == "message") >= 2)
            client.get("/health")
        texts = [item[2] for item in telegram.sent if item[0] == "message"]
        assert texts[0] == ERROR_REPLY, texts
        assert texts[1] == "Ответ на: нормальный", texts
        # неудачный ход не сохраняется в историю
        assert (CHAT_ID, "user", "сбой") not in store.messages


@test
def queue_overflow_keeps_polling() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = FakeStore()
        batch = [_update(i, f"в{i}") for i in range(1, 6)]
        # Telegram повторно отдаёт неподтверждённую пачку, пока offset не сдвинется
        telegram = FakeTelegram([list(batch) for _ in range(30)])
        agent = FakeAgent(delay=0.05)
        app = _run_polling(
            _settings(Path(tmp), queue_maxsize=1, telegram_poll_retry_seconds=0.02),
            telegram, store, agent,
        )
        with TestClient(app) as client:
            _wait_until(lambda: len(agent.calls) == 5, timeout=20)
            _wait_until(lambda: telegram.offsets and telegram.offsets[-1] == 6, timeout=20)
            client.get("/health")
        assert sorted(call[0] for call in agent.calls) == [f"в{i}" for i in range(1, 6)]
        assert all(uid in store.updates for uid in range(1, 6))


@test
def get_updates_error_does_not_stop_polling() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, agent = FakeStore(), FakeAgent()
        telegram = FakeTelegram([[_update(1, "после сбоя сети")]], fail_updates=2)
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(telegram.sent) >= 1)
            client.get("/health")
        assert telegram.sent == [("message", CHAT_ID, "Ответ на: после сбоя сети")]
        # первые два запроса getUpdates упали (offset ещё не подтверждён), затем offset = 1 + 1 = 2
        assert telegram.offsets[:3] == [None, None, None], telegram.offsets
        assert 2 in telegram.offsets


@test
def offset_confirms_received_updates() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, agent = FakeStore(), FakeAgent()
        telegram = FakeTelegram([[_update(5), _update(6)], [_update(9)]])
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(telegram.sent) >= 3)
            _wait_until(lambda: telegram.offsets and telegram.offsets[-1] == 10)
            client.get("/health")
        assert telegram.offsets[0] is None
        assert 7 in telegram.offsets and 10 in telegram.offsets, telegram.offsets


@test
def poller_stops_cleanly_on_shutdown() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, agent = FakeStore(), FakeAgent()
        telegram = FakeTelegram()
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(telegram.offsets) >= 2)
            client.get("/health")
        calls_after_shutdown = len(telegram.offsets)
        time.sleep(0.2)
        assert len(telegram.offsets) == calls_after_shutdown, "poller продолжает опрашивать после остановки"
        assert agent.calls == []


@test
def polling_disabled_does_not_poll() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, agent = FakeStore(), FakeAgent()
        telegram = FakeTelegram([[_update(1)]])
        app = _run_polling(
            _settings(Path(tmp), telegram_polling_enabled=False), telegram, store, agent
        )
        with TestClient(app) as client:
            time.sleep(0.2)
            client.get("/health")
        assert telegram.offsets == [] and telegram.webhook_info_calls == 0
        assert agent.calls == []


@test
def agent_client_validates_response() -> None:
    async def run() -> None:
        settings = BackendSettings(
            telegram_bot_token="123:token", agent_url="http://agent:8000", agent_timeout_seconds=5
        )
        valid = {
            "status": "success", "message": "ответ",
            "attachments": [{"type": "image", "path": "/app/data/images/a.png"}],
            "state": {"current_topic": {"title": "Тема", "process_id": 15}},
        }
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(200, json=valid)

        client = AgentClient(settings, transport=httpx.MockTransport(handler))
        try:
            result = await client.process(
                "вопрос", [Message(role="user", content="старое")], {"current_topic": None},
                request_id="req_client_1",
            )
        finally:
            await client.aclose()
        assert result.status == "success" and result.attachments[0].type == "image"
        assert seen[0]["message"] == "вопрос" and seen[0]["history"][0]["content"] == "старое"
        assert seen[0]["request_id"] == "req_client_1"

        bad_client = AgentClient(
            settings,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"status": "странный"})),
        )
        try:
            await bad_client.process("вопрос", [], None)
        except AgentClientError as exc:
            assert "Некорректный ответ" in str(exc)
        else:
            raise AssertionError("ожидалась AgentClientError на невалидном ответе")
        await bad_client.aclose()

        err_client = AgentClient(
            settings, transport=httpx.MockTransport(lambda request: httpx.Response(502, json={"detail": "x"}))
        )
        try:
            await err_client.process("вопрос", [], None)
        except AgentClientError as exc:
            assert "HTTP 502" in str(exc)
        else:
            raise AssertionError("ожидалась AgentClientError на HTTP 502")
        await err_client.aclose()

    asyncio.run(run())


@test
def telegram_set_webhook_sends_secret_and_false_drop_pending() -> None:
    """setWebhook: url, secret_token и drop_pending_updates=false в теле, без утечки в ошибках."""

    async def run() -> None:
        settings = BackendSettings(
            telegram_bot_token="123:token", telegram_api_base="https://api.telegram.org"
        )
        from urllib.parse import parse_qs

        from backend.app.services.telegram import TelegramClient

        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append({
                "path": request.url.path,
                **{k: v[0] for k, v in parse_qs(request.content.decode()).items()},
            })
            return httpx.Response(200, json={"ok": True, "result": True})

        client = TelegramClient(settings, transport=httpx.MockTransport(handler))
        try:
            result = await client.set_webhook(
                "https://example.ngrok-free.dev/webhook", "secret-token", drop_pending_updates=False
            )
        finally:
            await client.aclose()
        assert result is True
        assert seen == [{
            "path": "/bot123:token/setWebhook",
            "url": "https://example.ngrok-free.dev/webhook",
            "secret_token": "secret-token",
            "drop_pending_updates": "false",
        }], seen

    asyncio.run(run())


@test
def telegram_get_updates_passes_offset_and_timeout() -> None:
    """getUpdates: параметры запроса (offset, timeout, allowed_updates) и разбор списка обновлений."""

    async def run() -> None:
        settings = BackendSettings(telegram_bot_token="123:token", telegram_api_base="https://api.telegram.org")
        from urllib.parse import parse_qs

        from backend.app.services.telegram import TelegramClient

        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append({"path": request.url.path, **{k: v[0] for k, v in parse_qs(request.content.decode()).items()}})
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 10, "message": {"text": "x"}}]})

        client = TelegramClient(settings, transport=httpx.MockTransport(handler))
        try:
            first = await client.get_updates(None, 25)
            second = await client.get_updates(11, 25)
        finally:
            await client.aclose()
        assert first == [{"update_id": 10, "message": {"text": "x"}}]
        assert second == first
        assert seen[0]["path"] == "/bot123:token/getUpdates"
        assert seen[0]["timeout"] == "25", seen[0]
        assert json.loads(seen[0]["allowed_updates"]) == ["message", "callback_query"], seen[0]
        assert "offset" not in seen[0]
        assert seen[1]["offset"] == "11"

    asyncio.run(run())


@test
def health_returns_ok() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        telegram = FakeTelegram()
        app = _run_polling(_settings(Path(tmp)), telegram, FakeStore(), FakeAgent())
        with TestClient(app) as client:
            response = client.get("/health")
        assert response.status_code == 200 and response.json() == {"status": "ok"}


@test
def webhook_accepts_valid_secret_and_json() -> None:
    """POST /webhook: верный секрет и корректный JSON → 200 {"ok": true}, агент не вызывается."""
    with tempfile.TemporaryDirectory() as tmp:
        settings = _settings(
            Path(tmp),
            telegram_webhook_secret="test-webhook-secret",
            telegram_polling_enabled=False,
        )
        agent, telegram = FakeAgent(), FakeTelegram()
        app = _run_polling(settings, telegram, FakeStore(), agent)
        update = {
            "update_id": 12345,
            "message": {
                "message_id": 1,
                "date": 0,
                "chat": {"id": 1, "type": "private"},
                "from": {"id": 1, "is_bot": False, "first_name": "Test"},
                "text": "test update",
            },
        }
        with TestClient(app) as client:
            response = client.post(
                "/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"},
                json=update,
            )
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}, response.text
        assert agent.calls == [], agent.calls
        assert telegram.sent == [], telegram.sent


@test
def webhook_delivers_allowed_message_to_worker_and_agent() -> None:
    """POST /webhook с разрешённым chat_id ставит обновление в очередь и получает ответ агента."""
    with tempfile.TemporaryDirectory() as tmp:
        settings = _settings(
            Path(tmp),
            telegram_webhook_secret="test-webhook-secret",
            telegram_polling_enabled=False,
        )
        agent, telegram = FakeAgent(), FakeTelegram()
        app = _run_polling(settings, telegram, FakeStore(), agent)
        update = _update(777, "привет из webhook")
        with TestClient(app) as client:
            response = client.post(
                "/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"},
                json=update,
            )
            assert response.status_code == 200, response.text
            _wait_until(lambda: len(telegram.sent) >= 1)
            # повторная доставка того же update_id не обрабатывается дважды
            duplicate = client.post(
                "/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"},
                json=update,
            )
            assert duplicate.status_code == 200, duplicate.text
            time.sleep(0.05)
        assert len(agent.calls) == 1, agent.calls
        assert agent.calls[0][0] == "привет из webhook", agent.calls
        assert telegram.sent == [("message", CHAT_ID, "Ответ на: привет из webhook")], telegram.sent


@test
def webhook_rejects_wrong_secret() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings = _settings(
            Path(tmp),
            telegram_webhook_secret="test-webhook-secret",
            telegram_polling_enabled=False,
        )
        app = _run_polling(settings, FakeTelegram(), FakeStore(), FakeAgent())
        with TestClient(app) as client:
            response = client.post(
                "/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-secret"},
                json={"update_id": 1},
            )
        assert response.status_code == 403, response.text


@test
def webhook_rejects_missing_secret_header() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings = _settings(
            Path(tmp),
            telegram_webhook_secret="test-webhook-secret",
            telegram_polling_enabled=False,
        )
        app = _run_polling(settings, FakeTelegram(), FakeStore(), FakeAgent())
        with TestClient(app) as client:
            response = client.post("/webhook", json={"update_id": 1})
        assert response.status_code == 403, response.text


@test
def webhook_rejects_invalid_json() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings = _settings(
            Path(tmp),
            telegram_webhook_secret="test-webhook-secret",
            telegram_polling_enabled=False,
        )
        app = _run_polling(settings, FakeTelegram(), FakeStore(), FakeAgent())
        with TestClient(app) as client:
            response = client.post(
                "/webhook",
                headers={
                    "X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret",
                    "Content-Type": "application/json",
                },
                content=b"{not valid json",
            )
        assert response.status_code == 400, response.text


@test
def webhook_fails_closed_without_configured_secret() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings = _settings(
            Path(tmp),
            telegram_webhook_secret="",
            telegram_polling_enabled=False,
        )
        app = _run_polling(settings, FakeTelegram(), FakeStore(), FakeAgent())
        with TestClient(app) as client:
            response = client.post(
                "/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "anything"},
                json={"update_id": 1},
            )
        assert response.status_code == 503, response.text


@test
def dialog_store_persists_in_postgres() -> None:
    """История и state в БД переживают пересоздание хранилища (перезапуск backend'а)."""
    import psycopg

    from backend.app.database.dialog import DialogStore

    settings = BackendSettings(telegram_bot_token="123:token")
    chat_id, update_id = 990001, 990001
    try:
        with psycopg.connect(**settings.db_conninfo) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as exc:
        print(f"  (пропуск: PostgreSQL недоступен — {type(exc).__name__})")
        return

    store = DialogStore(settings)
    store.init_schema()
    try:
        assert store.register_update(update_id) is True
        assert store.register_update(update_id) is False
        state = {"current_topic": {"title": "Оформление производства без заказа", "process_id": 15}}
        store.save_turn(chat_id, "вопрос", "ответ", state)
        history, loaded_state = DialogStore(settings).load_dialog(chat_id, 20)
        assert [(m.role, m.content) for m in history] == [("user", "вопрос"), ("assistant", "ответ")]
        assert loaded_state == state
        assert store.clear_dialog(chat_id) == 2
        cleared_history, cleared_state = DialogStore(settings).load_dialog(chat_id, 20)
        assert cleared_history == [] and cleared_state == {}
        with psycopg.connect(**settings.db_conninfo) as conn:
            archived = conn.execute(
                "SELECT count(*) FROM telegram_messages "
                "WHERE chat_id = %s AND cleared_at IS NOT NULL",
                (chat_id,),
            ).fetchone()[0]
        assert archived == 2, archived
    finally:
        with psycopg.connect(**settings.db_conninfo) as conn:
            conn.execute("DELETE FROM telegram_messages WHERE chat_id = %s", (chat_id,))
            conn.execute("DELETE FROM telegram_chats WHERE chat_id = %s", (chat_id,))
            conn.execute("DELETE FROM telegram_updates WHERE update_id = %s", (update_id,))


@test
def routing_is_saved_to_request_log() -> None:
    """Результат маршрутизации сохраняется в записи request_log вместе с request_id."""
    from agent.schemas import RoutingInfo

    async def run() -> None:
        saved: list[dict] = []

        class FakeAdminStore:
            def save_request(self, row):
                saved.append(row)

            def touch_user(self, *args, **kwargs):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            store = FakeStore()
            telegram = FakeTelegram()

            async def handler(msg, hist, state, topic, clar):
                result = AgentResult(
                    status="success", message="Ответ из FAQ",
                    routing=RoutingInfo(
                        request_id="req_route", reason="faq", validation_result="valid",
                        faq_id=7, similarity=0.91, agent_called=False,
                        timings={"validation_sec": 0.001},
                    ),
                )
                for event in _stream_events([], state=state):
                    yield event
                yield {"type": "result", "result": result.model_dump()}

            agent = FakeStreamAgent(handler)
            settings = _settings(Path(tmp))
            from backend.app.services.worker import MessageWorker
            worker = MessageWorker(settings, agent=agent, telegram=telegram, store=store,
                                   admin_store=FakeAdminStore())
            from backend.app.services.requests import RequestRecord, utcnow
            record = RequestRecord(
                request_id="req_route", chat_id=CHAT_ID, user_id=USER_ID,
                user_name="Имя", username="user", message="привет из FAQ", received_at=utcnow(),
            )
            from backend.app.services.worker import IncomingMessage
            await worker.handle_message(IncomingMessage(
                update_id=1, chat_id=CHAT_ID, text="привет из FAQ", user_id=USER_ID,
                record=record,
            ))
            assert saved, "запись не сохранена"
            row = saved[-1]
            assert row["request_id"] == "req_route"
            assert row["routing"]["reason"] == "faq"
            assert row["routing"]["faq_id"] == 7
            assert row["routing"]["agent_called"] is False
            assert row["agent_status"] == "success"
            assert any(stage["key"] == "rag_agent" and "FAQ" in stage["subtitle"]
                       for stage in row["stages"]), row["stages"]
            assert agent.extra_calls[0]["request_id"] == "req_route"

    asyncio.run(run())


# ---------- запуск ----------



# ---------- новые сценарии: уточнение темы, кнопки, текст, стриминг ----------


class FakeStreamAgent(FakeAgent):
    """Заглушка агента с поточным вызовом process_stream."""

    def __init__(self, handler):
        self._stream_handler = handler
        self.calls = []
        self.extra_calls = []
        self.started = []
        self.finished = []

    async def process_stream(
        self, message, history, state, *, selected_topic=None, selected_step=None,
        clarification=None, request_id=None, faq_id=None,
    ):
        import inspect

        self.started.append(time.monotonic())
        self.calls.append((message, list(history), copy.deepcopy(state)))
        self.extra_calls.append({
            "selected_topic": selected_topic,
            "selected_step": selected_step,
            "clarification": clarification,
            "request_id": request_id,
            "faq_id": faq_id,
        })
        params = inspect.signature(self._stream_handler).parameters
        args = [message, history, state, selected_topic, clarification]
        if len(params) >= 6:
            args.append(faq_id)
        async for event in self._stream_handler(*args):
            yield event
        self.finished.append(time.monotonic())

    async def process(self, message, history, state, **kwargs):  # pragma: no cover
        raise AssertionError("legacy-путь не должен вызываться при наличии process_stream")


def _callback_update(update_id: int, data: str, *, message_id: int = 555, chat_id: int = CHAT_ID, user_id: int = USER_ID) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "data": data,
            "from": {"id": user_id},
            "message": {"chat": {"id": chat_id}, "message_id": message_id},
        },
    }


CLARIFY_OPTIONS = [
    {"process_id": 4, "title": "Производство без заказа"},
    {"process_id": 5, "title": "Учет ТМЦ в эксплуатации"},
]


def _stream_events(blocks, *, state=None, attachments=None, follow_up_options=None, follow_up_steps=None, faq_buttons=None):
    events = []
    for block in blocks:
        if block["type"] == "text":
            events.append({"type": "text_start"})
            text = block["content"]
            for i in range(0, len(text), 5):
                events.append({"type": "text_delta", "text": text[i:i + 5]})
            events.append({"type": "text_end", "text": text})
        else:
            events.append({"type": "image", "image_id": block["image_id"], "path": block["path"], "description": block.get("description")})
    from agent.schemas import AgentResponse
    result = AgentResult(
        status="success",
        message="",
        content=AgentResponse.model_validate({"status": "success", "content": blocks}).content,
        attachments=list(attachments or []),
        follow_up_options=list(follow_up_options or []),
        follow_up_steps=list(follow_up_steps or []),
        faq_buttons=list(faq_buttons or []),
        state=state or AgentState(),
    )
    events.append({"type": "result", "result": result.model_dump()})
    return events


@test
def clarification_keyboard_and_button_selection() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        files = _make_files(tmp_path)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "как это сделать?")]])

        async def handler(message, history, state, selected_topic, clarification):
            if selected_topic is None:
                yield {
                    "type": "result",
                    "result": AgentResult(
                        status="clarification",
                        message="Уточните, о каком процессе речь?",
                        topic_options=[TopicOption(**opt) for opt in CLARIFY_OPTIONS],
                        state=AgentState(),
                    ).model_dump(),
                }
                return
            topic = CurrentTopic(title=selected_topic["title"], process_id=selected_topic["process_id"])
            for event in _stream_events(
                [{"type": "text", "content": "Откройте журнал."}, {"type": "image", "image_id": 101, "path": str(files["image"]), "description": "Журнал"}],
                state=AgentState(current_topic=topic),
            ):
                yield event

        agent = FakeStreamAgent(handler)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(store.clarifications) == 1)
            row = next(iter(store.clarifications.values()))
            assert row["status"] == "active", row
            assert row["message_id"] is not None and row["original_message"] == "как это сделать?", row
            assert row["topic_options"] == CLARIFY_OPTIONS
            markup = telegram.sent_markup[0][2]
            buttons = [b for row_ in markup["inline_keyboard"] for b in row_]
            assert [b["text"] for b in buttons] == [o["title"] for o in CLARIFY_OPTIONS], buttons
            data = buttons[0]["callback_data"]
            assert data == f"clr:{row['id']}:0", data
            assert all(len(b["callback_data"]) <= 64 for b in buttons)
            telegram.batches.append([_callback_update(10, data, message_id=row["message_id"])])
            _wait_until(lambda: len(agent.calls) >= 2 and any(x[0] == "photo" for x in telegram.sent))
            client.get("/health")
        assert agent.calls[1][0] == "как это сделать?", agent.calls[1]
        assert agent.extra_calls[1]["selected_topic"] == {"process_id": 4, "title": "Производство без заказа"}
        assert agent.extra_calls[1]["clarification"] is None
        assert store.clarifications[row["id"]]["status"] == "consumed"
        assert (CHAT_ID, row["message_id"]) in telegram.markups_removed, telegram.markups_removed
        assert telegram.callback_answers, telegram.callback_answers
        assert store.states[CHAT_ID]["current_topic"]["process_id"] == 4
        # порядок: текстовая часть стрима → финальное сообщение, затем картинка
        kinds = [x[0] for x in telegram.sent]
        assert kinds[-2:] == ["message", "photo"], telegram.sent
        assert ("message", CHAT_ID, "Откройте журнал.") in telegram.sent, telegram.sent
        assert any(kind == "assistant" for _, kind, _ in store.messages), store.messages


@test
def old_or_invalid_callback_does_not_start_processing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "непонятно")]])

        class ClarifyAgent(FakeAgent):
            def __init__(self):
                super().__init__(lambda m, h, s: AgentResult(
                    status="clarification", message="Уточните тему",
                    topic_options=[TopicOption(**opt) for opt in CLARIFY_OPTIONS],
                ))

        agent = ClarifyAgent()
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(store.clarifications) == 1)
            row = next(iter(store.clarifications.values()))
            good = f"clr:{row['id']}:1"
            bad_id = "clr:deadbeef:0"
            bad_index = f"clr:{row['id']}:9"
            malformed = "мусор"
            # неверный id и мусор не запускают обработку
            telegram.batches.append([_callback_update(10, bad_id), _callback_update(11, malformed)])
            _wait_until(lambda: len(telegram.callback_answers) >= 1)
            assert len(agent.calls) == 1, agent.calls
            # неверный индекс: ожидание ещё активно, но обработка не запускается
            # (сначала проверим хороший выбор, затем повторим её — должно быть отклонено)
            telegram.batches.append([_callback_update(12, good)])
            _wait_until(lambda: len(agent.calls) >= 2)
            telegram.batches.append([_callback_update(13, good)])
            _wait_until(lambda: len(telegram.callback_answers) >= 3)
            telegram.batches.append([_callback_update(14, bad_index)])
            _wait_until(lambda: len(telegram.callback_answers) >= 4)
            time.sleep(0.1)
            client.get("/health")
        assert len(agent.calls) == 2, agent.calls
        assert agent.extra_calls[1]["selected_topic"] == {"process_id": 5, "title": "Учет ТМЦ в эксплуатации"}
        texts = [text for cid, text in telegram.callback_answers]
        assert any("неактуально" in (text or "").lower() for text in texts), texts


@test
def custom_text_cancels_clarification_and_is_passed_to_agent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "как это сделать?")]])

        class Agent(FakeAgent):
            def __init__(self):
                super().__init__(self._handle)

            def _handle(self, message, history, state):
                if message == "как это сделать?":
                    return AgentResult(
                        status="clarification", message="Уточните тему",
                        topic_options=[TopicOption(**opt) for opt in CLARIFY_OPTIONS],
                    )
                return AgentResult(
                    status="success", message="Инструкция по перемещению",
                    state=AgentState(current_topic=CurrentTopic(title="Перемещение товаров", process_id=7)),
                )

        agent = Agent()
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(store.clarifications) == 1)
            row = next(iter(store.clarifications.values()))
            assert agent.extra_calls[0]["clarification"] is None
            telegram.batches.append([_update(2, "Меня интересует оформление перемещения товара")])
            _wait_until(lambda: len(agent.calls) >= 2)
            time.sleep(0.05)
            client.get("/health")
        assert agent.calls[1][0] == "Меня интересует оформление перемещения товара"
        ctx = agent.extra_calls[1]["clarification"]
        assert ctx is not None, agent.extra_calls[1]
        assert ctx.original_message == "как это сделать?", ctx
        assert ctx.clarification_message == "Уточните тему", ctx
        assert agent.extra_calls[1]["selected_topic"] is None
        assert store.clarifications[row["id"]]["status"] == "cancelled", store.clarifications
        assert (CHAT_ID, row["message_id"]) in telegram.markups_removed
        assert len(agent.calls) == 2
        assert store.states[CHAT_ID]["current_topic"]["process_id"] == 7
        # история сохранена в порядке: исходный ход с уточнением, затем ответ на уточнение
        roles = [(kind, text) for _, kind, text in store.messages]
        assert roles[0] == ("user", "как это сделать?") and roles[1][0] == "assistant"
        assert roles[2] == ("user", "Меня интересует оформление перемещения товара")
        assert roles[3] == ("assistant", "Инструкция по перемещению")


@test
def new_full_question_during_clarification_updates_topic() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "непонятно")]])

        def handler(message, history, state):
            if message == "непонятно":
                return AgentResult(
                    status="clarification", message="Уточните тему",
                    topic_options=[TopicOption(**opt) for opt in CLARIFY_OPTIONS],
                )
            return AgentResult(
                status="success", message="Новый ответ",
                state=AgentState(current_topic=CurrentTopic(title="Создание заказа клиента", process_id=13)),
            )

        agent = FakeAgent(handler)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(store.clarifications) == 1)
            telegram.batches.append([_update(2, "Как создать заказ клиента?")])
            _wait_until(lambda: len(agent.calls) >= 2)
            client.get("/health")
        assert agent.extra_calls[1]["clarification"].original_message == "непонятно"
        assert store.states[CHAT_ID]["current_topic"]["process_id"] == 13
        assert len(store.clarifications) == 1 and next(iter(store.clarifications.values()))["status"] == "cancelled"


@test
def streaming_blocks_order_image_text_and_sending_error() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        files = _make_files(tmp_path)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "инструкция")]])

        async def handler(message, history, state, selected_topic, clarification):
            blocks = [
                {"type": "image", "image_id": 101, "path": str(files["image"]), "description": "Шаг 1"},
                {"type": "text", "content": "Откройте раздел документов."},
                {"type": "text", "content": "Выберите нужный тип документа."},
            ]
            for event in _stream_events(blocks):
                yield event

        agent = FakeStreamAgent(handler)
        settings = _settings(tmp_path, telegram_draft_interval_seconds=0.0)
        app = _run_polling(settings, telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: sum(1 for x in telegram.sent if x[0] == "message") >= 2)
            client.get("/health")
        kinds = [x[0] for x in telegram.sent]
        assert kinds == ["photo", "message", "message"], telegram.sent
        assert telegram.sent[0][2] == "step_01.png", telegram.sent[0]
        assert telegram.sent[1][2] == "Откройте раздел документов."
        assert telegram.sent[2][2] == "Выберите нужный тип документа."
        assert telegram.drafts, "черновики (sendMessageDraft) должны отправляться при стриминге"
        draft_texts = [d[2] for d in telegram.drafts]
        assert any("Откройте" in text for text in draft_texts), draft_texts
        # черновики идут до финального сообщения соответствующего блока
        assert len(telegram.drafts) >= 2


@test
def streaming_error_on_image_does_not_break_order() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        files = _make_files(tmp_path)
        bad_image = tmp_path / "images" / "step_99.png"
        bad_image.write_bytes(b"png")
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "инструкция")]], fail_on="step_99.png")

        async def handler(message, history, state, selected_topic, clarification):
            blocks = [
                {"type": "image", "image_id": 101, "path": str(bad_image), "description": "Плохая"},
                {"type": "text", "content": "После ошибки блок продолжает отправляться."},
                {"type": "image", "image_id": 102, "path": str(files["image"]), "description": "Хорошая"},
            ]
            for event in _stream_events(blocks):
                yield event

        agent = FakeStreamAgent(handler)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: any(x[0] == "photo" for x in telegram.sent))
            _wait_until(lambda: sum(1 for x in telegram.sent if x[0] == "message") >= 1)
            client.get("/health")
        kinds = [x[0] for x in telegram.sent]
        assert kinds == ["message", "photo"], telegram.sent
        assert telegram.sent[1][2] == "step_01.png"


@test
def streaming_error_mid_text_finalizes_partial_and_continues() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "первый")], [_update(2, "второй")]])

        async def handler(message, history, state, selected_topic, clarification):
            if message == "первый":
                yield {"type": "text_start"}
                yield {"type": "text_delta", "text": "Начало ответа"}
                raise AgentClientError("обрыв потока")
            yield {"type": "text_start"}
            yield {"type": "text_delta", "text": "Всё ок"}
            yield {"type": "text_end", "text": "Всё ок"}
            yield {"type": "result", "result": AgentResult(status="success", message="Всё ок").model_dump()}

        agent = FakeStreamAgent(handler)
        settings = _settings(tmp_path, telegram_draft_interval_seconds=0.0)
        app = _run_polling(settings, telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: any(x[0] == "message" and x[2] == "Всё ок" for x in telegram.sent))
            client.get("/health")
        messages = [x[2] for x in telegram.sent if x[0] == "message"]
        assert "Начало ответа" in messages, messages
        assert messages[-1] == "Всё ок", messages


@test
def two_messages_during_clarification_processed_once_each() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "непонятно")]])

        def handler(message, history, state):
            if message == "непонятно":
                return AgentResult(
                    status="clarification", message="Уточните",
                    topic_options=[TopicOption(**opt) for opt in CLARIFY_OPTIONS],
                )
            return AgentResult(status="success", message=f"Ответ: {message}")

        agent = FakeAgent(handler, delay=0.15)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(store.clarifications) == 1)
            telegram.batches.append([
                _update(2, "первое уточнение"),
                _update(3, "второе уточнение"),
            ])
            _wait_until(lambda: len(agent.calls) >= 3)
            time.sleep(0.15)
            client.get("/health")
        assert len(agent.calls) == 3, agent.calls
        assert agent.calls[1][0] == "первое уточнение" and agent.calls[2][0] == "второе уточнение"
        assert next(iter(store.clarifications.values()))["status"] == "cancelled"




@test
def follow_up_clarification_buttons_send_choice_as_text() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "Перемещение между складами")]])

        async def handler(message, history, state, selected_topic, clarification):
            if selected_topic is None and message == "Перемещение между складами":
                yield {
                    "type": "result",
                    "result": AgentResult(
                        status="clarification",
                        message="Уточните, какой шаг вас интересует?",
                        follow_up_options=["Открыть журнал", "Заполнить шапку"],
                        state=AgentState(),
                    ).model_dump(),
                }
                return
            for event in _stream_events(
                [{"type": "text", "content": f"Готовый ответ на: {message}"}],
                state=AgentState(),
            ):
                yield event

        agent = FakeStreamAgent(handler)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(store.clarifications) == 1)
            row = next(iter(store.clarifications.values()))
            assert row["status"] == "active", row
            markup = telegram.sent_markup[0][2]
            buttons = [b for row_ in markup["inline_keyboard"] for b in row_]
            assert [b["text"] for b in buttons] == ["Открыть журнал", "Заполнить шапку"], buttons
            telegram.batches.append([_callback_update(10, buttons[0]["callback_data"], message_id=row["message_id"])])
            _wait_until(lambda: len(agent.calls) >= 2 and len(telegram.sent) >= 2)
            client.get("/health")
        assert agent.calls[1][0] == "Открыть журнал", agent.calls[1]
        assert agent.extra_calls[1]["selected_topic"] is None, agent.extra_calls[1]
        assert row["status"] == "consumed", row
        sent_texts = [entry[2] for entry in telegram.sent if entry[0] == "message"]
        assert any("Готовый ответ на: Открыть журнал" in text for text in sent_texts), telegram.sent


@test
def success_answer_with_follow_up_options_gets_inline_keyboard() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "Перемещение между складами")]])

        async def handler(message, history, state, selected_topic, clarification):
            events = _stream_events([{"type": "text", "content": "Описание процесса. Уточните, какой шаг интересует?"}])
            result = AgentResult.model_validate(events[-1]["result"])
            result.follow_up_options = ["Шаг 1. Открыть журнал", "Шаг 2. Заполнить шапку"]
            events[-1] = {"type": "result", "result": result.model_dump()}
            for event in events:
                yield event

        agent = FakeStreamAgent(handler)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(store.clarifications) == 1)
            client.get("/health")
        row = next(iter(store.clarifications.values()))
        assert row["status"] == "active", row
        assert telegram.edited_markups, telegram.edited_markups
        chat_id, message_id, markup = telegram.edited_markups[-1]
        buttons = [b for row_ in markup["inline_keyboard"] for b in row_]
        assert [b["text"] for b in buttons] == ["Шаг 1. Открыть журнал", "Шаг 2. Заполнить шапку"], buttons
        assert buttons[0]["callback_data"] == f"clr:{row['id']}:0", buttons


@test
def draft_sending_is_non_blocking_and_cancelled_before_final_message() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        settings = _settings(tmp_path, telegram_draft_interval_seconds=0.0)
        telegram = FakeTelegram([])
        telegram.draft_delay = 0.4
        sender = BlockSender(settings, telegram, CHAT_ID, "private")

        async def scenario():
            sender.begin_text()
            started = time.monotonic()
            await sender.push_text("Начало ответа")
            push_elapsed = time.monotonic() - started
            started = time.monotonic()
            text, err = await sender.end_text("Начало ответа")
            end_elapsed = time.monotonic() - started
            return push_elapsed, end_elapsed, text, err

        push_elapsed, end_elapsed, text, err = asyncio.run(scenario())
        assert err is None, err
        assert text == "Начало ответа", text
        assert push_elapsed < 0.25, f"push_text ждал черновик: {push_elapsed:.3f}s"
        assert end_elapsed < 0.25, f"end_text ждал черновик: {end_elapsed:.3f}s"
        assert not telegram.drafts, telegram.drafts
        assert telegram.sent and telegram.sent[-1][2] == "Начало ответа", telegram.sent


@test
def callback_telegram_calls_are_parallel() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "как это сделать?")]])

        async def handler(message, history, state, selected_topic, clarification):
            if selected_topic is None:
                yield {
                    "type": "result",
                    "result": AgentResult(
                        status="clarification",
                        message="Уточните, о каком процессе речь?",
                        topic_options=[TopicOption(**opt) for opt in CLARIFY_OPTIONS],
                        state=AgentState(),
                    ).model_dump(),
                }
                return
            for event in _stream_events([{"type": "text", "content": "Готово."}]):
                yield event

        agent = FakeStreamAgent(handler)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(store.clarifications) == 1)
            row = next(iter(store.clarifications.values()))
            telegram.markup_delay = 0.25
            telegram.callback_delay = 0.25
            telegram.batches.append([_callback_update(77, f"clr:{row['id']}:0")])
            _wait_until(lambda: len(agent.calls) >= 2)
            client.get("/health")
        assert telegram.markup_span and telegram.callback_span, (telegram.markup_span, telegram.callback_span)
        m_start, m_end = telegram.markup_span
        c_start, c_end = telegram.callback_span
        assert max(m_start, c_start) < min(m_end, c_end), (telegram.markup_span, telegram.callback_span)


@test
def streaming_sends_document_attachments_after_text_without_duplicate_images() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        files = _make_files(tmp_path)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "инструкция")]])

        async def handler(message, history, state, selected_topic, clarification):
            blocks = [
                {"type": "image", "image_id": 101, "path": str(files["image"]), "description": "Шаг 1"},
                {"type": "text", "content": "Откройте раздел документов."},
            ]
            attachments = [
                Attachment(type="file", path=str(files["doc"]), description="Инструкция"),
            ]
            for event in _stream_events(blocks, attachments=attachments):
                yield event

        agent = FakeStreamAgent(handler)
        settings = _settings(tmp_path, telegram_draft_interval_seconds=0.0)
        app = _run_polling(settings, telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: any(x[0] == "document" for x in telegram.sent))
            client.get("/health")
        kinds = [x[0] for x in telegram.sent]
        assert kinds == ["photo", "message", "document"], telegram.sent
        assert telegram.sent[0][2] == "step_01.png", telegram.sent[0]
        assert telegram.sent[1][2] == "Откройте раздел документов.", telegram.sent[1]
        assert telegram.sent[2] == ("document", CHAT_ID, "Инструкция.docx", "Инструкция"), telegram.sent[2]


@test
def start_command_sends_greeting_without_agent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = FakeStore()
        store.states[CHAT_ID] = {"current_topic": {"title": "Тема", "process_id": 4}}
        telegram = FakeTelegram([[_update(1, "/start@PlasikaOkonbot")]])
        agent = FakeAgent()
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: any(x[0] == "message" for x in telegram.sent))
            client.get("/health")
        assert agent.calls == [], agent.calls
        assert telegram.sent == [("message", CHAT_ID, START_REPLY)], telegram.sent
        assert store.messages == [], store.messages
        assert store.states[CHAT_ID] == {"current_topic": {"title": "Тема", "process_id": 4}}


@test
def clearcontext_command_clears_context_but_keeps_archive() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "вопрос")], [_update(2, "/clearcontext")]])

        async def handler(message, history, state, selected_topic, clarification):
            state = AgentState(current_topic=CurrentTopic(title="Тема", process_id=4))
            for event in _stream_events([{"type": "text", "content": "Ответ"}], state=state):
                yield event

        agent = FakeStreamAgent(handler)
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: any(x[0] == "message" and x[2] == "Ответ" for x in telegram.sent))
            _wait_until(
                lambda: any(x[0] == "message" and x[2] == CLEAR_CONTEXT_REPLY for x in telegram.sent)
            )
            client.get("/health")
        assert len(agent.calls) == 1, agent.calls
        assert store.messages == [], store.messages
        assert store.states[CHAT_ID] == {}, store.states
        assert store.archived_messages == [
            (CHAT_ID, "user", "вопрос"), (CHAT_ID, "assistant", "Ответ")
        ], store.archived_messages

@test
def step_button_shows_note_keeps_history_and_passes_selected_step() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "Как создать документ?")]])
        step = StepOption(process_id=4, order_number=2, title="Шаг 2. Создать документ")

        async def handler(message, history, state, selected_topic, clarification):
            if len(agent.calls) == 1:
                for event in _stream_events(
                    [{"type": "text", "content": "Кратко о первом шаге."}],
                    state=AgentState(current_topic=CurrentTopic(title="Производство без заказа", process_id=4)),
                    follow_up_steps=[step],
                ):
                    yield event
                return
            for event in _stream_events(
                [{"type": "text", "content": "Подробно о шаге 2."}],
                state=AgentState(current_topic=CurrentTopic(title="Производство без заказа", process_id=4)),
            ):
                yield event

        agent = FakeStreamAgent(handler)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(store.clarifications) == 1)
            row = next(iter(store.clarifications.values()))
            option = row["topic_options"][0]
            assert option["step_process_id"] == 4 and option["step_order"] == 2, option
            assert option.get("process_id") is None, option
            # кнопка прикреплена к последнему сообщению (текст ответа)
            assert telegram.edited_markups, telegram.edited_markups
            markup = telegram.edited_markups[-1][2]
            data = markup["inline_keyboard"][0][0]["callback_data"]
            assert data == f"clr:{row['id']}:0", data
            telegram.batches.append([_callback_update(10, data, message_id=row["message_id"])])
            _wait_until(lambda: any(x[0] == "message" and x[2] == "Подробно о шаге 2." for x in telegram.sent))
            client.get("/health")

        assert len(agent.calls) == 2, agent.calls
        note = "Вы выбрали шаг 2. Создать документ"
        assert agent.calls[1][0] == note, agent.calls[1]
        assert agent.extra_calls[1]["selected_step"] == {
            "process_id": 4, "order_number": 2, "title": "Шаг 2. Создать документ"
        }, agent.extra_calls[1]
        ctx = agent.extra_calls[1]["clarification"]
        assert ctx is not None and ctx.original_message == "Как создать документ?", ctx
        assert agent.extra_calls[1]["selected_topic"] is None
        # пометка отправлена в чат и сохранена в истории как сообщение пользователя
        assert ("message", CHAT_ID, note) in telegram.sent, telegram.sent
        assert ("user", note) in [(kind, text) for _, kind, text in store.messages], store.messages
        assert store.clarifications[row["id"]]["status"] == "consumed"
        assert (CHAT_ID, row["message_id"]) in telegram.markups_removed


@test
def faq_button_opens_ready_answer_and_shows_step_buttons() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_callback_update(1, "faq:7", message_id=555)]])
        pages: list[tuple[int, int]] = []

        async def handler(message, history, state, selected_topic, clarification, faq_id):
            assert faq_id == 7, faq_id
            assert message == "", message
            for event in _stream_events(
                [{"type": "text", "content": "Готовый ответ по шагу."}],
                state=AgentState(current_topic=CurrentTopic(title="Процесс", process_id=4)),
                faq_buttons=[
                    FaqButton(step_id=41, label="Шаг 1. Открыть журнал"),
                    FaqButton(step_id=42, label="Шаг 2. Заполнить шапку"),
                    FaqButton(process_id=4, page=1, label="→ Далее"),
                ],
            ):
                yield event

        class FaqAgent(FakeStreamAgent):
            async def faq_page(self, process_id: int, page: int = 0):
                pages.append((process_id, page))
                return FaqPage(
                    process_id=process_id,
                    page=page,
                    pages=2,
                    buttons=[
                        FaqButton(step_id=43, label="Шаг 11. Последний шаг"),
                        FaqButton(process_id=process_id, page=0, label="← Назад"),
                    ],
                )

        agent = FaqAgent(handler)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: any(x[0] == "message" and x[2] == "Готовый ответ по шагу." for x in telegram.sent))
            _wait_until(lambda: any(
                markup and len(markup["inline_keyboard"]) >= 2
                for _, _, markup in telegram.edited_markups
            ))
            markup = next(
                markup for _, _, markup in telegram.edited_markups
                if markup and len(markup["inline_keyboard"]) >= 2
            )
            rows = markup["inline_keyboard"]
            assert rows[0][0]["callback_data"] == "faqstep:41", rows
            assert rows[1][0]["callback_data"] == "faqstep:42", rows
            assert rows[2][0]["callback_data"] == "faqpg:4:1", rows
            # клавиатура исходного сообщения снята, callback подтверждён
            assert (CHAT_ID, 555) in telegram.markups_removed, telegram.markups_removed
            assert telegram.callback_answers, telegram.callback_answers
            assert agent.calls[0][0] == "" and agent.extra_calls[0]["faq_id"] == 7
            # ответ готового FAQ сохраняется как assistant (пользовательского сообщения нет)
            assert store.messages == [(CHAT_ID, "assistant", "Готовый ответ по шагу.")], store.messages

            # нажатие стрелки перелистывает кнопки без вызова агента
            telegram.batches.append([_callback_update(10, "faqpg:4:1", message_id=777)])
            _wait_until(lambda: pages == [(4, 1)])
            _wait_until(lambda: any(
                markup and any(
                    btn["callback_data"] == "faqstep:43"
                    for row in markup["inline_keyboard"] for btn in row
                )
                for _, message_id, markup in telegram.edited_markups if message_id == 777
            ))
            page_markup = next(
                markup for _, message_id, markup in telegram.edited_markups
                if message_id == 777 and markup
            )
            assert page_markup["inline_keyboard"][0][0]["callback_data"] == "faqstep:43"
            assert page_markup["inline_keyboard"][1][0]["callback_data"] == "faqpg:4:0"
            client.get("/health")

        assert len(agent.calls) == 1, agent.calls
        assert len(telegram.callback_answers) >= 2, telegram.callback_answers


@test
def faq_goal_step_button_runs_llm_with_note_and_other_steps() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        store = FakeStore()
        telegram = FakeTelegram([[_callback_update(1, "faq:6", message_id=555)]])
        step_calls: list[int] = []

        async def handler(message, history, state, selected_topic, clarification, faq_id):
            if faq_id == 6:
                for event in _stream_events(
                    [{"type": "text", "content": "Цель и этапы процесса."}],
                    state=AgentState(current_topic=CurrentTopic(title="Процесс", process_id=4)),
                    faq_buttons=[
                        FaqButton(step_id=22, label="Шаг 1. Открыть журнал"),
                        FaqButton(step_id=23, label="Шаг 2. Заполнить шапку"),
                    ],
                ):
                    yield event
                return
            assert selected_topic is None and clarification is None
            for event in _stream_events(
                [{"type": "text", "content": "LLM: как заполнить шапку."}],
                state=AgentState(current_topic=CurrentTopic(title="Процесс", process_id=4)),
                follow_up_steps=[
                    StepOption(process_id=4, order_number=1, title="Шаг 1. Открыть журнал")
                ],
            ):
                yield event

        class StepFaqAgent(FakeStreamAgent):
            async def faq_step(self, step_id: int) -> SelectedStep:
                step_calls.append(step_id)
                return SelectedStep(
                    process_id=4, order_number=2, title="Заполнить шапку"
                )

        agent = StepFaqAgent(handler)
        app = _run_polling(_settings(tmp_path), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: any(
                x[0] == "message" and x[2] == "Цель и этапы процесса." for x in telegram.sent
            ))
            _wait_until(lambda: any(
                markup and any(
                    btn["callback_data"] == "faqstep:23"
                    for row in markup["inline_keyboard"] for btn in row
                )
                for _, _, markup in telegram.edited_markups
            ))
            goal_markup = next(
                markup for _, _, markup in telegram.edited_markups
                if markup and any(
                    btn["callback_data"] == "faqstep:23"
                    for row in markup["inline_keyboard"] for btn in row
                )
            )
            callbacks = [
                btn["callback_data"]
                for row in goal_markup["inline_keyboard"] for btn in row
            ]
            assert "faqstep:22" in callbacks and "faqstep:23" in callbacks, callbacks

            telegram.batches.append([_callback_update(2, "faqstep:23", message_id=888)])
            _wait_until(lambda: any(
                x[0] == "message" and x[2] == "LLM: как заполнить шапку."
                for x in telegram.sent
            ))
            _wait_until(lambda: len(agent.calls) >= 2)
            client.get("/health")

        note = "Вы выбрали шаг 2. Заполнить шапку"
        assert step_calls == [23], step_calls
        assert len(agent.calls) == 2, agent.calls
        assert agent.calls[1][0] == note, agent.calls[1]
        assert agent.extra_calls[1]["selected_step"] == {
            "process_id": 4, "order_number": 2, "title": "Заполнить шапку",
        }, agent.extra_calls[1]
        texts = [text for kind, _, text in telegram.sent if kind == "message"]
        assert texts.index(note) < texts.index("LLM: как заполнить шапку."), texts
        assert (CHAT_ID, 888) in telegram.markups_removed, telegram.markups_removed
        assert store.messages == [
            (CHAT_ID, "assistant", "Цель и этапы процесса."),
            (CHAT_ID, "user", note),
            (CHAT_ID, "assistant", "LLM: как заполнить шапку."),
        ], store.messages
        # после LLM-ответа по шагу предлагаются остальные шаги (кнопки clr:)
        follow_markup = next(
            markup for _, _, markup in telegram.edited_markups
            if markup and any(
                btn["callback_data"].startswith("clr:")
                and btn["text"] == "Шаг 1. Открыть журнал"
                for row in markup["inline_keyboard"] for btn in row
            )
        )
        assert follow_markup, telegram.edited_markups


@test
def llm_step_buttons_are_paginated_with_arrows() -> None:
    """После ответа LLM шаги показываются по 10 с ▶/◀; листание не вызывает LLM и не тратит выбор."""
    with tempfile.TemporaryDirectory() as tmp:
        store = FakeStore()
        telegram = FakeTelegram([[_update(1, "Как создать документ?")]])
        steps = [
            StepOption(process_id=4, order_number=index, title=f"Шаг {index}. Действие {index}")
            for index in range(1, 13)
        ]

        async def handler(message, history, state, selected_topic, clarification):
            if len(agent.calls) == 1:
                for event in _stream_events(
                    [{"type": "text", "content": "Кратко о процессе."}],
                    state=AgentState(current_topic=CurrentTopic(title="Процесс", process_id=4)),
                    follow_up_steps=steps,
                ):
                    yield event
                return
            for event in _stream_events(
                [{"type": "text", "content": "Подробно о шаге 12."}],
                state=AgentState(current_topic=CurrentTopic(title="Процесс", process_id=4)),
            ):
                yield event

        agent = FakeStreamAgent(handler)
        app = _run_polling(_settings(Path(tmp)), telegram, store, agent)
        with TestClient(app) as client:
            _wait_until(lambda: len(store.clarifications) == 1)
            row = next(iter(store.clarifications.values()))
            cid = row["id"]
            _wait_until(lambda: any(
                markup and any(
                    btn["callback_data"] == f"clrpg:{cid}:1"
                    for row_ in markup["inline_keyboard"] for btn in row_
                )
                for _, _, markup in telegram.edited_markups
            ))
            first_markup = next(
                markup for _, _, markup in telegram.edited_markups
                if markup and any(
                    btn["callback_data"] == f"clrpg:{cid}:1"
                    for row_ in markup["inline_keyboard"] for btn in row_
                )
            )
            first_rows = first_markup["inline_keyboard"]
            assert len(first_rows) == 11, first_rows  # 10 шагов + стрелка
            assert [r[0]["callback_data"] for r in first_rows[:10]] == [
                f"clr:{cid}:{i}" for i in range(10)
            ]
            assert first_rows[-1][0]["text"] == "▶", first_rows[-1]
            assert first_rows[-1][0]["callback_data"] == f"clrpg:{cid}:1"

            # листаем на вторую страницу: без LLM, запись уточнения остаётся active
            telegram.batches.append([
                _callback_update(10, f"clrpg:{cid}:1", message_id=row["message_id"])
            ])
            _wait_until(lambda: any(
                markup and any(
                    btn["callback_data"] == f"clr:{cid}:10"
                    for row_ in markup["inline_keyboard"] for btn in row_
                )
                for _, _, markup in telegram.edited_markups
            ))
            page2 = next(
                markup for _, _, markup in telegram.edited_markups
                if markup and any(
                    btn["callback_data"] == f"clr:{cid}:10"
                    for row_ in markup["inline_keyboard"] for btn in row_
                )
            )
            second_rows = page2["inline_keyboard"]
            assert len(second_rows) == 3, second_rows  # 2 шага + стрелка
            assert [r[0]["callback_data"] for r in second_rows[:2]] == [
                f"clr:{cid}:10", f"clr:{cid}:11"
            ]
            assert second_rows[-1][0]["text"] == "◀", second_rows[-1]
            assert second_rows[-1][0]["callback_data"] == f"clrpg:{cid}:0"
            assert len(agent.calls) == 1, agent.calls
            assert store.clarifications[cid]["status"] == "active"

            # выбор шага со второй страницы работает как обычно
            telegram.batches.append([
                _callback_update(11, f"clr:{cid}:11", message_id=row["message_id"])
            ])
            _wait_until(lambda: any(
                x[0] == "message" and x[2] == "Подробно о шаге 12." for x in telegram.sent
            ))
            client.get("/health")

        assert len(agent.calls) == 2, agent.calls
        assert agent.calls[1][0] == "Вы выбрали шаг 12. Действие 12", agent.calls[1]
        assert agent.extra_calls[1]["selected_step"] == {
            "process_id": 4, "order_number": 12, "title": "Шаг 12. Действие 12",
        }, agent.extra_calls[1]
        assert store.clarifications[cid]["status"] == "consumed"




@test
def dispatcher_deduper_has_bounded_size_and_ttl() -> None:
    now = [0.0]
    dedup = UpdateDeduper(maxsize=2, ttl_seconds=10.0, clock=lambda: now[0])
    dedup.add(1)
    now[0] = 1.0
    dedup.add(2)
    assert dedup.has(1)
    dedup.add(3)
    assert not dedup.has(1), "самый старый update_id должен вытесняться"
    assert dedup.has(2) and dedup.has(3)
    now[0] = 20.0
    assert not dedup.has(2), "запись должна истекать по TTL"
    assert len(dedup) == 0


@test
def webhook_returns_503_on_overflow_and_retries_same_update() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings = _settings(
            Path(tmp),
            telegram_webhook_secret="test-webhook-secret",
            telegram_polling_enabled=False,
            queue_maxsize=1,
            max_concurrent_chats=1,
            shutdown_grace_seconds=1.0,
        )
        agent, telegram, store = FakeAgent(delay=0.2), FakeTelegram(), FakeStore()
        app = _run_polling(settings, telegram, store, agent)
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"}
        with TestClient(app) as client:
            r1 = client.post("/webhook", headers=headers, json=_update(1, "первый"))
            assert r1.status_code == 200, r1.text
            _wait_until(lambda: len(agent.started) >= 1)
            r2 = client.post("/webhook", headers=headers, json=_update(2, "второй"))
            assert r2.status_code == 200, r2.text
            r3 = client.post("/webhook", headers=headers, json=_update(3, "третий"))
            assert r3.status_code == 503, r3.text
            assert r3.headers.get("retry-after") == "1", r3.headers
            _wait_until(lambda: len(telegram.sent) >= 2)
            # update_id=3 не был помечен как принятый, поэтому повтор после освобождения очереди проходит
            retry = client.post("/webhook", headers=headers, json=_update(3, "третий"))
            assert retry.status_code == 200, retry.text
            _wait_until(lambda: len(telegram.sent) >= 3)
        assert [c[0] for c in agent.calls] == ["первый", "второй", "третий"], agent.calls


@test
def dispatcher_runs_different_chats_in_parallel_up_to_limit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings = _settings(
            Path(tmp),
            allowed_chat_id="42 43",
            telegram_webhook_secret="test-webhook-secret",
            telegram_polling_enabled=False,
            queue_maxsize=10,
            max_concurrent_chats=2,
            shutdown_grace_seconds=2.0,
        )
        agent, telegram = FakeAgent(delay=0.25), FakeTelegram()
        app = _run_polling(settings, telegram, FakeStore(), agent)
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"}
        with TestClient(app) as client:
            r1 = client.post("/webhook", headers=headers,
                             json=_update(1, "от 42", chat_id=42, user_id=42))
            r2 = client.post("/webhook", headers=headers,
                             json=_update(2, "от 43", chat_id=43, user_id=43))
            assert r1.status_code == 200 and r2.status_code == 200
            _wait_until(lambda: len(telegram.sent) >= 2)
        assert len(agent.calls) == 2, agent.calls
        assert max(agent.started) < min(agent.finished), (
            f"разные чаты должны обрабатываться параллельно: "
            f"started={agent.started}, finished={agent.finished}"
        )


@test
def dispatcher_limit_one_keeps_different_chats_sequential() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings = _settings(
            Path(tmp),
            allowed_chat_id="42 43",
            telegram_webhook_secret="test-webhook-secret",
            telegram_polling_enabled=False,
            queue_maxsize=10,
            max_concurrent_chats=1,
            shutdown_grace_seconds=2.0,
        )
        agent, telegram = FakeAgent(delay=0.15), FakeTelegram()
        app = _run_polling(settings, telegram, FakeStore(), agent)
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"}
        with TestClient(app) as client:
            for update in (
                _update(1, "от 42", chat_id=42, user_id=42),
                _update(2, "от 43", chat_id=43, user_id=43),
            ):
                assert client.post("/webhook", headers=headers, json=update).status_code == 200
            _wait_until(lambda: len(telegram.sent) >= 2)
        assert len(agent.calls) == 2, agent.calls
        assert not (max(agent.started) < min(agent.finished)), (
            f"при лимите 1 чаты не должны накладываться: "
            f"started={agent.started}, finished={agent.finished}"
        )


@test
def dispatcher_cancels_long_handler_after_grace_period() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(
                Path(tmp),
                shutdown_grace_seconds=0.05,
                max_concurrent_chats=1,
            )
            started = asyncio.Event()
            cancelled = asyncio.Event()

            async def handler(envelope) -> None:
                started.set()
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

            dispatcher = UpdateDispatcher(settings, handler)
            dispatcher.start()
            result = await dispatcher.submit(_update(1, "долгий запрос"))
            assert result.status == SUBMIT_ACCEPTED, result
            await asyncio.wait_for(started.wait(), timeout=1.0)
            began = time.monotonic()
            await dispatcher.stop(grace_seconds=0.05)
            elapsed = time.monotonic() - began
            assert cancelled.is_set(), "долгий handler должен быть отменён после grace-периода"
            assert elapsed < 1.0, f"stop не должен зависать: {elapsed:.2f}s"
            assert dispatcher.busy == 0

    asyncio.run(scenario())



@test
def long_history_is_trimmed_before_agent_request() -> None:
    """История > 20k символов не должна приводить к 422 от агента (регресс длинных диалогов)."""
    with tempfile.TemporaryDirectory() as tmp:
        store = FakeStore()
        for index in range(20):
            role = "user" if index % 2 == 0 else "assistant"
            store.messages.append((CHAT_ID, role, f"сообщение-{index} " + "а" * 1200))
        telegram, agent = FakeTelegram(), FakeAgent()
        settings = _settings(
            Path(tmp),
            telegram_polling_enabled=False,
            telegram_webhook_secret="test-webhook-secret",
        )
        app = _run_polling(settings, telegram, store, agent)
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-webhook-secret"}
        with TestClient(app) as client:
            response = client.post("/webhook", headers=headers, json=_update(1, "новый вопрос"))
            assert response.status_code == 200, response.text
            _wait_until(lambda: len(telegram.sent) >= 1)
        history = agent.calls[0][1]
        assert history, "история не должна быть пустой"
        assert len(history) <= 20
        assert all(len(message.content) <= 4000 for message in history)
        assert sum(len(message.content) for message in history) <= 20000
        assert history[-1].content.startswith("сообщение-19 ")


@test
def admin_search_escapes_like_and_dates_respect_timezone() -> None:
    from zoneinfo import ZoneInfo
    from backend.app.api.admin import _parse_date
    from backend.app.database.admin_store import _like_pattern

    assert _like_pattern("100%_x\\") == "%100\\%\\_x\\\\%"
    tz = ZoneInfo("Europe/Moscow")
    start = _parse_date("2026-12-30", tz=tz)
    end = _parse_date("2026-12-30", tz=tz, end_of_day=True)
    assert start is not None and start.isoformat() == "2026-12-30T00:00:00+03:00"
    assert end is not None and end.isoformat() == "2026-12-31T00:00:00+03:00"


@test
def worker_finalizes_request_log_when_handler_raises() -> None:
    async def run() -> None:
        saved: list[dict] = []

        class FakeAdminStore:
            def save_request(self, row):
                saved.append(row)

        class ExplodingStore(FakeStore):
            def load_dialog(self, chat_id, limit):
                raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            telegram = FakeTelegram()
            from backend.app.services.requests import RequestRecord, utcnow
            from backend.app.services.worker import IncomingMessage, MessageWorker

            worker = MessageWorker(
                settings, agent=FakeAgent(), telegram=telegram,
                store=ExplodingStore(), admin_store=FakeAdminStore(),
            )
            record = RequestRecord(
                request_id="req_fail", chat_id=CHAT_ID, user_id=USER_ID,
                user_name="Имя", username="user", message="вопрос", received_at=utcnow(),
            )
            await worker.handle_message(IncomingMessage(
                update_id=1, chat_id=CHAT_ID, text="вопрос", user_id=USER_ID, record=record,
            ))
            assert saved, "запись об ошибке не сохранена в request_log"
            row = saved[-1]
            assert row["status"] == "error"
            assert row["finished_at"] is not None
            assert "RuntimeError" in (row["error"] or "")
            assert any(stage["key"] == "telegram_send" for stage in row["stages"])

    asyncio.run(run())


@test
def worker_finalizes_request_log_on_cancellation() -> None:
    async def run() -> None:
        saved: list[dict] = []

        class FakeAdminStore:
            def save_request(self, row):
                saved.append(row)

        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            telegram = FakeTelegram()
            agent = FakeAgent(delay=10.0)
            from backend.app.services.requests import RequestRecord, utcnow
            from backend.app.services.worker import IncomingMessage, MessageWorker

            worker = MessageWorker(
                settings, agent=agent, telegram=telegram,
                store=FakeStore(), admin_store=FakeAdminStore(),
            )
            record = RequestRecord(
                request_id="req_cancel", chat_id=CHAT_ID, user_id=USER_ID,
                user_name="Имя", username="user", message="долгий", received_at=utcnow(),
            )
            task = asyncio.create_task(worker.handle_message(IncomingMessage(
                update_id=1, chat_id=CHAT_ID, text="долгий", user_id=USER_ID, record=record,
            )))
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            assert saved, "запись отменённого запроса не сохранена"
            row = saved[-1]
            assert row["status"] == "error"
            assert "отменена" in (row["error"] or "").lower()

    asyncio.run(run())


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass
    failed = 0
    for func in TESTS:
        try:
            func()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {func.__name__}: {type(exc).__name__}: {exc}")
        else:
            print(f"PASS {func.__name__}")
    print(f"\nИтого: {len(TESTS) - failed} из {len(TESTS)} проверок пройдено")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
