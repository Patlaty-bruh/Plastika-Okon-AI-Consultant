"""Тесты Backend-сервиса (Telegram-шлюз) с заглушками Telegram, агента и хранилища.

Запуск:  .venv\\Scripts\\python tests\\test_backend.py

Сценарии:
  1.  Webhook с неверным секретом — 403, сообщение не ставится в очередь.
  2.  Webhook от постороннего chat_id — 200 ok, сообщение не обрабатывается.
  3.  Повторная доставка update_id — обрабатывается один раз.
  4.  Успешный сценарий: агент вызван, текст и вложения отправлены, история и state сохранены.
  5.  Второе сообщение получает историю (последние 20) и state первого.
  6.  Два сообщения подряд обрабатываются строго последовательно (без наложения).
  7.  Вложения: несуществующий файл, путь вне базы знаний, недопустимое расширение — отклонены.
  8.  Ошибка отправки одного вложения не мешает остальным и не останавливает consumer.
  9.  Ошибка агента — пользователю ERROR_REPLY, consumer продолжает работу.
  10. Переполнение очереди — webhook всё равно отвечает 200.
  11. AgentClient: валидный ответ → AgentResult; битый ответ → AgentClientError.
  12. healthcheck backend'а.
  13. Хранилище диалогов в PostgreSQL (если БД доступна): state и история переживают «перезапуск».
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

from agent.schemas import AgentResult, AgentState, Attachment, CurrentTopic, Message  # noqa: E402
from backend.app.config import BackendSettings  # noqa: E402
from backend.app.main import create_app  # noqa: E402
from backend.app.services.agent_client import AgentClient, AgentClientError  # noqa: E402
from backend.app.services.telegram import TelegramError  # noqa: E402
from backend.app.services.worker import ERROR_REPLY  # noqa: E402

TESTS = []
SECRET = "test-secret"
CHAT_ID = 42


def test(func):
    TESTS.append(func)
    return func


# ---------- заглушки ----------


class FakeStore:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str, str]] = []
        self.states: dict[int, dict] = {}
        self.updates: set[int] = set()
        self.schema_inits = 0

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


class FakeTelegram:
    def __init__(self, fail_on: str | None = None) -> None:
        self.sent: list[tuple] = []
        self.fail_on = fail_on

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sent.append(("message", chat_id, text))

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

    async def process(self, message: str, history: list[Message], state: dict) -> AgentResult:
        self.started.append(time.monotonic())
        self.calls.append((message, list(history), copy.deepcopy(state)))
        if self._delay:
            await asyncio.sleep(self._delay)
        self.finished.append(time.monotonic())
        if self._handler is not None:
            return self._handler(message, history, state)
        return AgentResult(status="success", message=f"Ответ на: {message}")

    async def aclose(self) -> None:
        return None


# ---------- вспомогательные функции ----------


def _update(update_id: int, text: str | None = "вопрос", chat_id: int = CHAT_ID) -> dict:
    message: dict = {"chat": {"id": chat_id}}
    if text is not None:
        message["text"] = text
    return {"update_id": update_id, "message": message}


def _headers(secret: str = SECRET) -> dict[str, str]:
    return {"X-Telegram-Bot-Api-Secret-Token": secret}


def _settings(tmp: Path, **overrides) -> BackendSettings:
    docs = tmp / "docs"
    images = tmp / "images"
    docs.mkdir(exist_ok=True)
    images.mkdir(exist_ok=True)
    values = dict(
        telegram_bot_token="123:token",
        telegram_webhook_secret=SECRET,
        allowed_chat_id=str(CHAT_ID),
        knowledge_base_path=docs,
        images_path=images,
        queue_maxsize=100,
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


# ---------- тесты ----------


@test
def webhook_rejects_wrong_secret() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, telegram, agent = FakeStore(), FakeTelegram(), FakeAgent()
        app = create_app(_settings(Path(tmp)), store=store, telegram=telegram, agent=agent)
        with TestClient(app) as client:
            response = client.post("/telegram/webhook", json=_update(1), headers=_headers("wrong"))
            time.sleep(0.1)
        assert response.status_code == 403, response.text
        assert not agent.calls and not store.updates


@test
def webhook_rejects_stranger_chat() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, telegram, agent = FakeStore(), FakeTelegram(), FakeAgent()
        app = create_app(_settings(Path(tmp)), store=store, telegram=telegram, agent=agent)
        with TestClient(app) as client:
            response = client.post("/telegram/webhook", json=_update(1, chat_id=999), headers=_headers())
            time.sleep(0.1)
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}
        assert not agent.calls and not store.messages


@test
def webhook_deduplicates_update_id() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, telegram, agent = FakeStore(), FakeTelegram(), FakeAgent()
        app = create_app(_settings(Path(tmp)), store=store, telegram=telegram, agent=agent)
        with TestClient(app) as client:
            for _ in range(3):
                response = client.post("/telegram/webhook", json=_update(7), headers=_headers())
                assert response.status_code == 200, response.text
            _wait_until(lambda: len(telegram.sent) >= 1)
            time.sleep(0.1)
        assert len(agent.calls) == 1, agent.calls
        assert store.messages.count((CHAT_ID, "user", "вопрос")) == 1


@test
def success_sends_text_and_attachments_and_saves_turn() -> None:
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
        store, telegram = FakeStore(), FakeTelegram()
        agent = FakeAgent(lambda m, h, s: result)
        app = create_app(_settings(tmp_path), store=store, telegram=telegram, agent=agent)
        with TestClient(app) as client:
            response = client.post("/telegram/webhook", json=_update(1, "Как оформить?"), headers=_headers())
            assert response.status_code == 200, response.text
            _wait_until(lambda: len(telegram.sent) >= 3)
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
def second_message_receives_history_and_state() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        first_result = AgentResult(
            status="clarification", message="Уточните, пожалуйста",
            state=AgentState(current_topic=CurrentTopic(title="Оформление производства", process_id=15)),
        )
        store, telegram = FakeStore(), FakeTelegram()
        agent = FakeAgent(lambda m, h, s: first_result)
        app = create_app(_settings(Path(tmp)), store=store, telegram=telegram, agent=agent)
        with TestClient(app) as client:
            client.post("/telegram/webhook", json=_update(1, "первый вопрос"), headers=_headers())
            _wait_until(lambda: len(agent.calls) >= 1)
            client.post("/telegram/webhook", json=_update(2, "второй вопрос"), headers=_headers())
            _wait_until(lambda: len(agent.calls) >= 2)
        assert agent.calls[0][2] == {}, agent.calls[0][2]
        history, state = agent.calls[1][1], agent.calls[1][2]
        assert [(m.role, m.content) for m in history] == [
            ("user", "первый вопрос"), ("assistant", "Уточните, пожалуйста"),
        ], history
        assert state["current_topic"] == {"title": "Оформление производства", "process_id": 15}


@test
def messages_processed_strictly_sequentially() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, telegram = FakeStore(), FakeTelegram()
        agent = FakeAgent(lambda m, h, s: AgentResult(status="success", message="ok"), delay=0.25)
        app = create_app(_settings(Path(tmp)), store=store, telegram=telegram, agent=agent)
        with TestClient(app) as client:
            for update_id in (1, 2, 3):
                response = client.post(
                    "/telegram/webhook", json=_update(update_id, f"вопрос {update_id}"), headers=_headers()
                )
                assert response.status_code == 200, response.text
            _wait_until(lambda: len(telegram.sent) >= 3, timeout=15)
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
        store, telegram = FakeStore(), FakeTelegram()
        app = create_app(_settings(tmp_path), store=store, telegram=telegram, agent=FakeAgent(lambda m, h, s: result))
        with TestClient(app) as client:
            client.post("/telegram/webhook", json=_update(1), headers=_headers())
            _wait_until(lambda: any(item[0] in ("photo", "document") for item in telegram.sent))
            time.sleep(0.1)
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
        store, telegram = FakeStore(), FakeTelegram(fail_on="step_01.png")
        app = create_app(_settings(tmp_path), store=store, telegram=telegram, agent=FakeAgent(lambda m, h, s: result))
        with TestClient(app) as client:
            client.post("/telegram/webhook", json=_update(1, "первый"), headers=_headers())
            _wait_until(lambda: any(item[0] == "document" for item in telegram.sent))
            client.post("/telegram/webhook", json=_update(2, "второй"), headers=_headers())
            _wait_until(lambda: sum(1 for item in telegram.sent if item[0] == "message") >= 2)
        kinds = [item[0] for item in telegram.sent]
        assert kinds.count("message") == 2, kinds
        assert kinds.count("document") == 2, kinds


@test
def agent_error_sends_error_reply_and_continues() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        class FailingOnce(FakeAgent):
            async def process(self, message, history, state):
                if message == "сбой":
                    raise AgentClientError("агент недоступен")
                return await super().process(message, history, state)

        store, telegram = FakeStore(), FakeTelegram()
        app = create_app(_settings(tmp_path), store=store, telegram=telegram, agent=FailingOnce())
        with TestClient(app) as client:
            client.post("/telegram/webhook", json=_update(1, "сбой"), headers=_headers())
            _wait_until(lambda: any(item[0] == "message" for item in telegram.sent))
            client.post("/telegram/webhook", json=_update(2, "нормальный"), headers=_headers())
            _wait_until(lambda: sum(1 for item in telegram.sent if item[0] == "message") >= 2)
        texts = [item[2] for item in telegram.sent if item[0] == "message"]
        assert texts[0] == ERROR_REPLY, texts
        assert texts[1] == "Ответ на: нормальный", texts
        # неудачный ход не сохраняется в историю
        assert (CHAT_ID, "user", "сбой") not in store.messages


@test
def queue_overflow_still_returns_ok() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store, telegram = FakeStore(), FakeTelegram()
        agent = FakeAgent(delay=0.3)
        app = create_app(_settings(Path(tmp), queue_maxsize=1), store=store, telegram=telegram, agent=agent)
        with TestClient(app) as client:
            responses = [
                client.post("/telegram/webhook", json=_update(i, f"в{i}"), headers=_headers())
                for i in range(1, 6)
            ]
            _wait_until(lambda: len(telegram.sent) >= 1, timeout=15)
            time.sleep(1.0)
        assert all(r.status_code == 200 for r in responses), [r.status_code for r in responses]
        assert 1 <= len(agent.calls) < 5, agent.calls
        assert len(telegram.sent) == len(agent.calls)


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
            result = await client.process("вопрос", [Message(role="user", content="старое")], {"current_topic": None})
        finally:
            await client.aclose()
        assert result.status == "success" and result.attachments[0].type == "image"
        assert seen[0]["message"] == "вопрос" and seen[0]["history"][0]["content"] == "старое"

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
def health_returns_ok() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(_settings(Path(tmp)), store=FakeStore(), telegram=FakeTelegram(), agent=FakeAgent())
        with TestClient(app) as client:
            response = client.get("/health")
        assert response.status_code == 200 and response.json() == {"status": "ok"}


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
    finally:
        with psycopg.connect(**settings.db_conninfo) as conn:
            conn.execute("DELETE FROM telegram_messages WHERE chat_id = %s", (chat_id,))
            conn.execute("DELETE FROM telegram_chats WHERE chat_id = %s", (chat_id,))
            conn.execute("DELETE FROM telegram_updates WHERE update_id = %s", (update_id,))


# ---------- запуск ----------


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
