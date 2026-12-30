"""Тесты HTTP-слоя RAG-агента (POST /process, GET /health) с подменённым DocAgent.

Запуск:  .venv\\Scripts\\python tests\\test_agent_api.py
"""

from __future__ import annotations

import os

# Тесты не должны отправлять трассировку Opik в реальный проект.
os.environ["OPIK_ENABLED"] = "false"

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from agent.api import build_app  # noqa: E402
from agent.errors import AgentLLMError  # noqa: E402
from agent.schemas import AgentResult, AgentState, CurrentTopic  # noqa: E402
from rag1c.config import Settings  # noqa: E402

TESTS = []


def test(func):
    TESTS.append(func)
    return func


class FakeDocAgent:
    """Подмена DocAgent: запоминает аргументы и возвращает заданный результат."""

    def __init__(self, result: AgentResult | None = None, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, list, object]] = []
        self._result = result or AgentResult(status="success", message="Ответ агента")
        self._error = error

    async def process_message(self, message, history=None, state=None, **kwargs):
        self.calls.append((message, list(history or []), state))
        if self._error is not None:
            raise self._error
        return self._result


def _client(agent: FakeDocAgent) -> TestClient:
    settings = Settings(_env_file=None, admin_api_key="test-agent-key")
    return TestClient(
        build_app(agent=agent, settings=settings),
        headers={"X-API-Key": "test-agent-key"},
    )


class FakePageAgent(FakeDocAgent):
    def __init__(self) -> None:
        super().__init__()
        self.page_calls: list[tuple[int, int]] = []

    async def faq_page(self, process_id: int, page: int = 0):
        self.page_calls.append((process_id, page))
        from agent.schemas import FaqButton, FaqPage
        return FaqPage(
            process_id=process_id,
            page=page,
            pages=2,
            buttons=[
                FaqButton(faq_id=10, label="Шаг 11. Последний шаг"),
                FaqButton(process_id=process_id, page=0, label="← Назад"),
            ],
        )


@test
def health_returns_ok() -> None:
    with _client(FakeDocAgent()) as client:
        response = client.get("/health")
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok"}


@test
def process_returns_agent_result_and_passes_history_state() -> None:
    topic = CurrentTopic(title="Оформление производства без заказа", process_id=15)
    result = AgentResult(
        status="success", message="Готовый ответ",
        attachments=[{"type": "image", "path": "/app/data/images/a.png", "description": "Скриншот"}],
        state=AgentState(current_topic=topic),
    )
    fake = FakeDocAgent(result)
    payload = {
        "message": "Как оформить производство без заказа?",
        "history": [
            {"role": "user", "content": "привет"},
            {"role": "assistant", "content": "здравствуйте"},
        ],
        "state": {"current_topic": {"title": "Старая тема", "process_id": 3}},
    }
    with _client(fake) as client:
        response = client.post("/process", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    assert body["message"] == "Готовый ответ"
    assert body["attachments"][0]["type"] == "image"
    assert body["state"]["current_topic"]["process_id"] == 15
    assert fake.calls and fake.calls[0][0] == payload["message"]
    assert [m.role for m in fake.calls[0][1]] == ["user", "assistant"]
    assert fake.calls[0][2].current_topic.process_id == 3


@test
def process_accepts_missing_state_and_empty_history() -> None:
    fake = FakeDocAgent()
    with _client(fake) as client:
        response = client.post("/process", json={"message": "вопрос"})
    assert response.status_code == 200, response.text
    assert fake.calls[0][1] == []
    assert fake.calls[0][2] is None


@test
def process_rejects_empty_message() -> None:
    fake = FakeDocAgent()
    with _client(fake) as client:
        response = client.post("/process", json={"message": ""})
    assert response.status_code == 422, response.text
    assert not fake.calls


@test
def process_maps_value_error_to_422() -> None:
    fake = FakeDocAgent(error=ValueError("Сообщение не должно быть пустым"))
    with _client(fake) as client:
        response = client.post("/process", json={"message": "вопрос"})
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Некорректный запрос"


@test
def process_rejects_missing_or_wrong_api_key() -> None:
    fake = FakeDocAgent()
    settings = Settings(_env_file=None, admin_api_key="test-agent-key")
    with TestClient(build_app(agent=fake, settings=settings)) as client:
        missing = client.post("/process", json={"message": "вопрос"})
        wrong = client.post(
            "/process", json={"message": "вопрос"},
            headers={"X-API-Key": "wrong-key"},
        )
    assert missing.status_code == 401, missing.text
    assert wrong.status_code == 401, wrong.text
    assert not fake.calls


@test
def api_fails_closed_when_agent_key_is_not_configured() -> None:
    fake = FakeDocAgent()
    settings = Settings(_env_file=None, admin_api_key=None)
    with TestClient(build_app(agent=fake, settings=settings)) as client:
        response = client.post("/process", json={"message": "вопрос"})
    assert response.status_code == 503, response.text
    assert not fake.calls


@test
def process_rejects_oversized_message_and_history() -> None:
    fake = FakeDocAgent()
    with _client(fake) as client:
        long_message = client.post("/process", json={"message": "а" * 2001})
        long_history = client.post(
            "/process",
            json={"message": "вопрос", "history": [{"role": "user", "content": "а" * 4001}]},
        )
    assert long_message.status_code == 422, long_message.text
    assert long_history.status_code == 422, long_history.text
    assert not fake.calls


@test
def process_maps_llm_error_to_502() -> None:
    fake = FakeDocAgent(error=AgentLLMError("LLM недоступна"))
    with _client(fake) as client:
        response = client.post("/process", json={"message": "вопрос"})
    assert response.status_code == 502, response.text
    assert response.json()["detail"] == "Ошибка обработки запроса"


# ---------- запуск ----------



class FakeStreamDocAgent(FakeDocAgent):
    async def process_message_stream(self, message, history=None, state=None, **kwargs):
        yield {"type": "text_start"}
        yield {"type": "text_delta", "text": "Поток "}
        yield {"type": "text_delta", "text": "ответа"}
        yield {"type": "text_end", "text": "Поток ответа"}
        yield {"type": "result", "result": {"status": "success", "message": "Поток ответа"}}


@test
def process_stream_returns_ndjson_events() -> None:
    fake = FakeStreamDocAgent()
    payload = {"message": "вопрос", "selected_topic": {"process_id": 4, "title": "Производство без заказа"}}
    with _client(fake) as client:
        response = client.post("/process/stream", json=payload)
    assert response.status_code == 200, response.text
    events = [json.loads(line) for line in response.text.splitlines() if line.strip()]
    assert [e["type"] for e in events] == ["text_start", "text_delta", "text_delta", "text_end", "result"], events
    assert events[0]["type"] == "text_start"
    assert "".join(e.get("text", "") for e in events if e["type"] == "text_delta") == "Поток ответа"
    assert events[-1]["result"]["status"] == "success"

@test
def faq_page_returns_step_buttons_for_requested_page() -> None:
    fake = FakePageAgent()
    with _client(fake) as client:
        response = client.post("/faq/page", json={"process_id": 4, "page": 1})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["process_id"] == 4 and body["page"] == 1, body
    assert body["pages"] == 2, body
    assert body["buttons"][0]["faq_id"] == 10, body
    assert body["buttons"][1]["page"] == 0, body
    assert fake.page_calls == [(4, 1)], fake.page_calls
    assert not fake.calls, fake.calls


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
