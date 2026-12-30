"""Тесты FAQ-роутера: валидатор, intent-правила, FAQ (process/step), fallback, API, кэш.

Запуск:  .venv\\Scripts\\python tests\\test_router.py
"""

from __future__ import annotations

import os

os.environ["OPIK_ENABLED"] = "false"

import asyncio
import json
import math
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from agent.api import build_app  # noqa: E402
from agent.faq import (  # noqa: E402
    FAQService,
    build_process_faq_answer,
    build_step_faq_answer,
)
from agent.router import (  # noqa: E402
    IntentRules,
    MessageRouter,
    MessageValidator,
    HOW_ARE_YOU_REPLY,
    GREETING_REPLY,
    THANKS_REPLY,
)
from agent.schemas import AgentResult, SelectedStep  # noqa: E402
from rag1c.config import Settings  # noqa: E402
from rag1c.embeddings import Embedder  # noqa: E402

TESTS = []


def test(func):
    TESTS.append(func)
    return func


def _run(coro):
    return asyncio.run(coro)


# ---------- заглушки ----------

PROCESS_ID = 4
STEP_1 = 41
STEP_2 = 42


class FakeEmbedder:
    """Управляемые эмбеддинги: текст → заранее заданный вектор, счётчик вызовов."""

    def __init__(self, vectors: dict[str, list[float]] | None = None) -> None:
        self.vectors = vectors or {}
        self.calls: list[str] = []

    def embed_query(self, text: str) -> np.ndarray:
        self.calls.append(text)
        vector = self.vectors.get(text, [0.01, 0.01, 0.01])
        arr = np.asarray(vector, dtype=np.float32)
        norm = float(np.linalg.norm(arr)) or 1.0
        return arr / norm


class FakeFAQStore:
    """In-memory аналог KnowledgeStore для FAQ (интерфейс методов совпадает)."""

    def __init__(self, *, docs_dir: Path, image_paths: list[tuple[int, int, str, str]]) -> None:
        self.docs_dir = docs_dir
        self.image_paths = image_paths
        self.entries: dict[int, dict[str, Any]] = {}
        self.seq = 0

    def seed(self, **row: Any) -> dict[str, Any]:
        self.seq += 1
        entry = {
            "id": self.seq,
            "question": row["question"],
            "answer": row["answer"],
            "level": row.get("level", "process"),
            "process_id": row.get("process_id", PROCESS_ID),
            "step_id": row.get("step_id"),
            "embedding": list(row.get("embedding", [0.0, 0.0, 1.0])),
            "is_active": row.get("is_active", True),
        }
        self.entries[entry["id"]] = entry
        return dict(entry)

    # --- документация ---

    def get_process_tree(self, process_id: int) -> dict[str, Any]:
        if process_id != PROCESS_ID:
            raise KeyError(process_id)
        return {
            "id": PROCESS_ID,
            "title": "Производство без заказа",
            "description": "Описание процесса производства без заказа.",
            "source_file_name": "Производство без заказа.docx",
            "source_file_path": "ERP/Производство без заказа.docx",
            "content_hash": "hash",
            "steps": [
                {
                    "id": STEP_1, "order_number": 1, "title": "Шаг 1. Открыть журнал",
                    "short_description": "Открыть журнал производства.",
                    "content": "1. Открыть журнал.\n2. Проверить список.",
                    "previous_step_id": None, "next_step_id": STEP_2,
                },
                {
                    "id": STEP_2, "order_number": 2, "title": "Шаг 2. Создать документ",
                    "short_description": "Создать документ производства без заказа.",
                    "content": "1. Нажать Создать.\n2. Заполнить шапку.",
                    "previous_step_id": STEP_1, "next_step_id": None,
                },
            ],
        }

    def get_processes_by_ids(self, ids: list[int]) -> list[dict[str, Any]]:
        if PROCESS_ID in ids:
            return [{
                "id": PROCESS_ID,
                "title": "Производство без заказа",
                "description": "Описание процесса производства без заказа.",
                "source_file_name": "Производство без заказа.docx",
                "source_file_path": "ERP/Производство без заказа.docx",
            }]
        return []

    def get_images_by_step_ids(self, step_ids: list[int]) -> list[dict[str, Any]]:
        rows = []
        for step_id, order, path, description in self.image_paths:
            if step_id in step_ids:
                rows.append({
                    "id": 100 + order + step_id, "step_id": step_id, "order_number": order,
                    "image_path": path, "description": description,
                    "caption": f"Рис. {order}. {description}", "highlights": None,
                })
        rows.sort(key=lambda row: (row["step_id"], row["order_number"], row["id"]))
        return rows

    # --- FAQ CRUD ---

    def create_faq(self, question, answer, level, process_id, step_id, embedding):
        return self.seed(
            question=question, answer=answer, level=level, process_id=process_id,
            step_id=step_id, embedding=list(embedding),
        )

    def get_faq(self, faq_id: int):
        row = self.entries.get(faq_id)
        return dict(row) if row else None

    def list_faq(self, active_only: bool = False):
        rows = [dict(row) for row in self.entries.values()
                if not active_only or row["is_active"]]
        rows.sort(key=lambda row: row["id"])
        return rows

    def update_faq(self, faq_id: int, fields: dict[str, Any]):
        row = self.entries.get(faq_id)
        if row is None:
            return None
        for key, value in fields.items():
            if key == "embedding":
                value = list(value)
            row[key] = value
        return dict(row)

    def set_faq_active(self, faq_id: int, active: bool):
        row = self.entries.get(faq_id)
        if row is None:
            return None
        row["is_active"] = active
        return dict(row)

    def search_faq(self, query_vec, limit: int = 5, level: str | None = None):
        q = np.asarray(query_vec, dtype=np.float32)
        q_norm = float(np.linalg.norm(q)) or 1.0
        hits = []
        for row in self.entries.values():
            if not row["is_active"]:
                continue
            if level is not None and row.get("level") != level:
                continue
            vec = np.asarray(row["embedding"], dtype=np.float32)
            v_norm = float(np.linalg.norm(vec)) or 1.0
            similarity = float(np.dot(q, vec) / (q_norm * v_norm))
            hits.append({**row, "similarity": similarity})
        hits.sort(key=lambda row: (-row["similarity"], row["id"]))
        return hits[:limit]


def _fixture(tmp: Path, vectors: dict[str, list[float]] | None = None, **settings_overrides):
    docs_dir = tmp / "docs"
    (docs_dir / "ERP").mkdir(parents=True)
    doc_file = docs_dir / "ERP" / "Производство без заказа.docx"
    doc_file.write_text("docx", encoding="utf-8")
    image_1 = tmp / "img_step42_1.png"
    image_2 = tmp / "img_step42_2.png"
    image_1.write_bytes(b"png1")
    image_2.write_bytes(b"png2")
    missing = tmp / "missing.png"
    store = FakeFAQStore(
        docs_dir=docs_dir,
        image_paths=[
            # намеренно в обратном порядке: FAQ обязан вернуть по order_number
            (STEP_2, 2, str(image_2), "Второй скриншот"),
            (STEP_2, 1, str(image_1), "Первый скриншот"),
            (STEP_2, 3, str(missing), "Потерянный скриншот"),
            (STEP_1, 1, str(image_1), "Скриншот первого шага"),
        ],
    )
    embedder = FakeEmbedder(vectors or {})
    settings_kwargs: dict[str, Any] = {
        "_env_file": None,
        "docs_dir": docs_dir,
        "embedding_query_cache_size": 8,
        "faq_min_similarity": 0.65,
        "faq_ambiguity_margin": 0.03,
        "faq_search_limit": 5,
    }
    settings_kwargs.update(settings_overrides)
    settings_kwargs.setdefault("admin_api_key", "test-router-key")
    settings = Settings(**settings_kwargs)
    service = FAQService(settings, store=store, embedder=embedder)
    router = MessageRouter(settings, faq=service)
    return settings, store, embedder, service, router, doc_file


# ---------- валидатор ----------


@test
def validator_rejects_garbage_but_keeps_short_dialog_messages() -> None:
    validator = MessageValidator()
    for garbage, reason in (
        ("", "empty"),
        ("   \n\t", "empty"),
        ("!!! ??? ...", "only_symbols"),
        ("аааааааааааа", "repetitive"),
        ("asdasdasdasdasdasd", "repetitive"),
        ("привет " * 400, "too_long"),
    ):
        result = validator.validate(garbage)
        assert not result.is_valid, (garbage, result)
        assert result.reason == reason, (garbage, result)
    for good in ("да", "нет", "шаг 5", "подробнее", "Как оформить производство без заказа?"):
        assert validator.validate(good).is_valid, good


@test
def intent_rules_classify_greetings_thanks_and_continuations() -> None:
    rules = IntentRules()
    for text, reply in (
        ("привет", GREETING_REPLY),
        ("Привет!!!", GREETING_REPLY),
        ("ЗДРАВСТВУЙТЕ", GREETING_REPLY),
        ("ку", GREETING_REPLY),
        ("добрый день!", GREETING_REPLY),
        ("как дела?", HOW_ARE_YOU_REPLY),
        ("спасибо", THANKS_REPLY),
        # опечатки и перестановки букв в коротких фразах
        ("Првиет", GREETING_REPLY),
        ("превет", GREETING_REPLY),
        ("привт!", GREETING_REPLY),
        ("Ку бро", GREETING_REPLY),
        ("спасиб", THANKS_REPLY),
        ("как дел?", HOW_ARE_YOU_REPLY),
    ):
        decision = rules.classify(text)
        assert decision.kind == "direct_response" and decision.reply == reply, (text, decision)

    for text in (
        "да", "нет", "Ага!", "подробнее", "расскажи подробнее",
        "а как это сделать?", "а дальше", "а если", "шаг 5",
        "подробнее про пятый шаг", "я имел в виду другое",
    ):
        decision = rules.classify(text)
        assert decision.kind == "direct_agent", (text, decision)
    # полноценный вопрос про шаг не должен отсекаться как короткая ссылка — его ищет FAQ
    for text in (
        "Как заполнить пятый шаг?", "Как заполнить 5 шаг?",
        "Как делают производство без заказа?", "Как делать нарезку плёнки?",
    ):
        assert rules.classify(text).kind == "none", text


# ---------- 1-3, 7-10: маршрутизация без Agent ----------


@test
def garbage_does_not_create_embeddings_or_call_agent() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, store, embedder, service, router, _ = _fixture(Path(tmp))
            # даже если в FAQ есть похожая запись, мусор отсекается раньше
            store.seed(question="!!!", answer="ответ", process_id=PROCESS_ID,
                       embedding=[1.0, 0.0, 0.0])
            decision = await router.route("!!! ???")
            assert decision.reason == "invalid"
            assert decision.result is not None and decision.result.status == "success"
            assert decision.agent_called is False
            assert embedder.calls == [], embedder.calls
    _run(run())


@test
def greetings_return_ready_reply_without_embeddings() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, embedder, _, router, _ = _fixture(Path(tmp))
            for text in ("Здравствуйте!", "Првиет", "Ку бро"):
                decision = await router.route(text)
                assert decision.reason == "direct_response", text
                assert decision.result is not None
                assert decision.result.message == GREETING_REPLY
                assert decision.agent_called is False
            assert embedder.calls == []
    _run(run())


@test
def short_follow_up_messages_go_to_agent_without_faq_embeddings() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _, embedder, _, router, _ = _fixture(Path(tmp))
            for text in ("да", "нет", "подробнее", "шаг 5"):
                decision = await router.route(text)
                assert decision.reason == "direct_agent", (text, decision)
                assert decision.result is None
                assert decision.agent_called is True
            assert embedder.calls == []
    _run(run())


@test
def faq_ambiguous_or_weak_match_falls_back_to_agent() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            question = "Как оформить производство без заказа?"
            other = "Оформление производства без заказа"
            weak = "Расскажи про отпуск материалов"
            # запрос совпадает с двумя FAQ одинаково → неоднозначно
            _, store, embedder, service, router, _ = _fixture(
                Path(tmp),
                vectors={
                    question: [1.0, 0.0, 0.0],
                    "Дубликат вопроса": [1.0, 0.0, 0.0],
                    "Сильный вопрос": [1.0, 0.0, 0.0],
                    other: [1.0, 0.0, 0.0],
                    weak: [0.0, 1.0, 0.0],
                },
            )
            service.create(question, "Ответ 1", process_id=PROCESS_ID)
            service.create("Дубликат вопроса", "Ответ 2", process_id=PROCESS_ID)
            embedder.calls.clear()
            decision = await router.route(question)
            assert decision.reason == "agent_fallback", decision
            assert decision.result is None and decision.agent_called is True
            assert embedder.calls == [question], embedder.calls

            # слабое совпадение (ниже порога) → Agent
            store.entries.clear()
            service.create(question, "Ответ 1", process_id=PROCESS_ID)
            embedder.calls.clear()
            decision = await router.route(weak)
            assert decision.reason == "agent_fallback", decision
            assert decision.agent_called is True
            assert decision.similarity is not None and decision.similarity < 0.65
    _run(run())


@test
def no_faq_match_embeds_message_once_then_agent() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            question = "Совершенно новый вопрос без FAQ"
            _, _, embedder, _, router, _ = _fixture(
                Path(tmp), vectors={question: [1.0, 0.0, 0.0]}
            )
            decision = await router.route(question)
            assert decision.reason == "agent_fallback"
            assert decision.agent_called is True
            assert embedder.calls == [question], "embedding исходного сообщения должен быть один"
    _run(run())


# ---------- 4-6, 8: FAQ process/step и вложения ----------


@test
def faq_process_returns_answer_document_and_state() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            question = "Как оформить производство без заказа?"
            _, _, embedder, service, router, doc_file = _fixture(
                Path(tmp), vectors={question: [1.0, 0.0, 0.0]}
            )
            service.create(question, "Готовый ответ про процесс", process_id=PROCESS_ID)
            embedder.calls.clear()
            decision = await router.route(question)
            assert decision.reason == "faq", decision
            assert decision.faq_id is not None
            assert decision.similarity is not None and decision.similarity > 0.99
            assert decision.agent_called is False
            assert embedder.calls == [question]
            result = decision.result
            assert result is not None and result.status == "success"
            assert result.message == "Готовый ответ про процесс"
            assert [block.type for block in result.content] == ["text"]
            assert len(result.attachments) == 1
            assert result.attachments[0].type == "file"
            assert Path(result.attachments[0].path).resolve() == doc_file.resolve()
            assert result.attachments[0].description == "Производство без заказа.docx"
            assert result.state.current_topic is not None
            assert result.state.current_topic.process_id == PROCESS_ID
            # кнопки шагов ведут к LLM-ответу, а не к сохранённому FAQ шага
            assert [btn.step_id for btn in result.faq_buttons] == [STEP_1, STEP_2], result.faq_buttons
            assert all(btn.faq_id is None for btn in result.faq_buttons)
    _run(run())


@test
def faq_step_entries_are_not_served_by_faq() -> None:
    """FAQ верхнего уровня (цели); про шаги рассказывает LLM, записи шагов не отвечают."""
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            question = "Как создать документ производства без заказа?"
            _, _, embedder, service, router, _ = _fixture(
                Path(tmp), vectors={question: [0.0, 0.0, 1.0]}
            )
            step_entry = service.create(
                question, "Готовый ответ про шаг", process_id=PROCESS_ID, step_id=STEP_2
            )
            embedder.calls.clear()
            decision = await router.route(question)
            assert decision.reason == "agent_fallback", decision
            assert decision.result is None and decision.agent_called is True
            assert embedder.calls == [question]
            assert service.open(step_entry.id).status == "not_found"
            full = build_step_faq_answer(
                service._store, PROCESS_ID, STEP_2  # type: ignore[arg-type]
            )
            assert "1. Нажать Создать." in full
    _run(run())


@test
def faq_without_process_file_returns_text_only() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            question = "Вопрос про процесс без файла"
            _, store, _, service, router, doc_file = _fixture(
                Path(tmp), vectors={question: [1.0, 0.0, 0.0]}
            )
            doc_file.unlink()
            service.create(question, "Только текст", process_id=PROCESS_ID)
            decision = await router.route(question)
            assert decision.reason == "faq" and decision.result is not None
            assert decision.result.message == "Только текст"
            assert decision.result.attachments == []
    _run(run())


@test
def second_question_after_faq_is_routed_through_faq_again() -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q1 = "Как оформить производство без заказа?"
            q2 = "Как создать документ?"
            _, _, embedder, service, router, _ = _fixture(
                Path(tmp),
                vectors={q1: [1.0, 0.0, 0.0], q2: [0.0, 1.0, 0.0]},
            )
            service.create(q1, "Ответ процесса", process_id=PROCESS_ID)
            service.create(q2, "Ответ процесса 2", process_id=PROCESS_ID)
            embedder.calls.clear()

            first = await router.route(q1)
            second = await router.route(q2)
            assert first.reason == "faq" and second.reason == "faq", (first, second)
            assert first.result.message == "Ответ процесса"
            assert second.result.message == "Ответ процесса 2"
            assert embedder.calls == [q1, q2]
    _run(run())


# ---------- FAQ CRUD ----------


@test
def faq_crud_recomputes_embedding_only_when_question_changes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        question = "Вопрос FAQ"
        _, _, embedder, service, _, _ = _fixture(
            Path(tmp), vectors={question: [1.0, 0.0, 0.0]}
        )
        entry = service.create(question, "Первый ответ", process_id=PROCESS_ID, step_id=STEP_2)
        assert entry.level == "step" and entry.step_id == STEP_2
        assert len(embedder.calls) == 1
        assert entry.embedding == [1.0, 0.0, 0.0]

        # изменение только ответа не пересчитывает embedding
        updated = service.update(entry.id, answer="Новый ответ")
        assert updated is not None and updated.answer == "Новый ответ"
        assert len(embedder.calls) == 1, "при изменении ответа embedding пересчитываться не должен"

        # изменение вопроса пересчитывает embedding
        updated = service.update(entry.id, question="Новый вопрос FAQ")
        assert updated is not None and updated.question == "Новый вопрос FAQ"
        assert len(embedder.calls) == 2, "при изменении вопроса embedding должен пересчитаться"

        # отключение и включение
        disabled = service.set_active(entry.id, False)
        assert disabled is not None and disabled.is_active is False
        assert [item.id for item in service.list(active_only=True)] == []
        assert [item.id for item in service.list(active_only=False)] == [entry.id]
        enabled = service.set_active(entry.id, True)
        assert enabled is not None and enabled.is_active is True

        # построители ответов из документации
        assert "Производство без заказа" in build_process_faq_answer(
            service._store, PROCESS_ID  # type: ignore[arg-type]
        )
        assert "Создать документ" in build_step_faq_answer(
            service._store, PROCESS_ID, STEP_2  # type: ignore[arg-type]
        )


# ---------- кэш query embeddings ----------


class _FakeModel:
    def __init__(self) -> None:
        self.encoded: list[list[str]] = []

    def encode(self, texts, **kwargs):
        self.encoded.append(list(texts))
        return np.asarray(
            [[1.0, 0.0, 0.0] if "оформить" in text else [0.0, 1.0, 0.0] for text in texts],
            dtype=np.float32,
        )


@test
def query_embedding_cache_reuses_same_text() -> None:
    settings = Settings(_env_file=None, embedding_query_cache_size=8)
    embedder = Embedder(settings)
    fake_model = _FakeModel()
    embedder._model = fake_model  # отключаем тяжёлую загрузку модели в unit-тесте
    first = embedder.embed_queries(["Как оформить производство?"])
    second = embedder.embed_queries(["Как оформить производство?"])
    third = embedder.embed_queries(["Другой вопрос"])
    assert len(fake_model.encoded) == 2, fake_model.encoded
    assert np.allclose(first, second) and not np.allclose(first, third)
    assert all(text.endswith("Другой вопрос") for group in fake_model.encoded[1:] for text in group)


# ---------- HTTP API: роутер подключён ----------


class _FakeDocAgent:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def process_message(self, message, history=None, state=None, **kwargs):
        self.calls.append({"message": message, **kwargs})
        return AgentResult(status="success", message=f"agent:{message}")

    async def process_message_stream(self, message, history=None, state=None, **kwargs):
        self.calls.append({"message": message, **kwargs})
        yield {"type": "text_start"}
        yield {"type": "text_delta", "text": f"agent:{message}"}
        yield {"type": "text_end", "text": f"agent:{message}"}
        yield {
            "type": "result",
            "result": AgentResult(status="success", message=f"agent:{message}").model_dump(),
        }


@test
def store_faq_row_handles_pgvector_vector() -> None:
    from rag1c.store import KnowledgeStore

    class PgVectorValue:
        def to_list(self) -> list[float]:
            return [0.1, 0.2]

    row = KnowledgeStore._faq_dict(
        (1, "q", "a", "process", 4, None, PgVectorValue(), True),
        KnowledgeStore._FAQ_KEYS,
    )
    assert row["embedding"] == [0.1, 0.2]


@test
def api_routes_direct_response_and_faq_without_calling_agent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        question = "Как оформить производство без заказа?"
        settings, store, embedder, service, router, doc_file = _fixture(
            Path(tmp), vectors={question: [1.0, 0.0, 0.0]}
        )
        service.create(question, "Ответ FAQ", process_id=PROCESS_ID)
        agent = _FakeDocAgent()
        app = build_app(agent=agent, settings=settings, router=router)
        with TestClient(app, headers={"X-API-Key": "test-router-key"}) as client:
            direct = client.post("/process", json={"message": "привет", "request_id": "req_direct"})
            assert direct.status_code == 200, direct.text
            body = direct.json()
            assert body["message"] == GREETING_REPLY
            assert body["routing"]["reason"] == "direct_response"
            assert body["routing"]["request_id"] == "req_direct"
            assert body["routing"]["agent_called"] is False

            faq = client.post("/process/stream", json={"message": question, "request_id": "req_faq"})
            assert faq.status_code == 200, faq.text
            events = [json.loads(line) for line in faq.text.splitlines() if line.strip()]
            assert [e["type"] for e in events] == [
                "text_start", "text_delta", "text_end", "result"
            ], events
            result = events[-1]["result"]
            assert result["message"] == "Ответ FAQ"
            assert result["routing"]["reason"] == "faq"
            assert result["routing"]["faq_id"] is not None
            assert result["attachments"][0]["type"] == "file"

            garbage = client.post("/process", json={"message": "!!!", "request_id": "req_bad"})
            assert garbage.status_code == 200
            assert garbage.json()["routing"]["reason"] == "invalid"

            fallback = client.post(
                "/process", json={"message": "Совершенно новый вопрос", "request_id": "req_agent"}
            )
            assert fallback.status_code == 200, fallback.text
            assert fallback.json()["routing"]["reason"] == "agent_fallback"

            # выбранный кнопкой шаг идёт сразу в Agent, без FAQ/embeddings и без routing-решения роутера
            embedder.calls.clear()
            step = {
                "message": "Вы выбрали шаг 2. Создать документ",
                "selected_step": {
                    "process_id": PROCESS_ID, "order_number": 2,
                    "title": "Шаг 2. Создать документ",
                },
                "request_id": "req_step",
            }
            step_response = client.post("/process", json=step)
            assert step_response.status_code == 200, step_response.text
            assert agent.calls[-1]["selected_step"] is not None
            assert agent.calls[-1]["selected_step"].order_number == 2
            assert embedder.calls == [], "выбор шага не должен вызывать FAQ-поиск"
            assert step_response.json().get("routing") is None
            assert fallback.json()["routing"]["request_id"] == "req_agent"
            assert fallback.json()["routing"]["agent_called"] is True
            assert any(call["message"] == "Совершенно новый вопрос" for call in agent.calls)

            assert all(call["message"] != question for call in agent.calls)
            assert all(call["message"] != "привет" for call in agent.calls)
            assert all(call["message"] != "!!!" for call in agent.calls)


@test
def faq_buttons_paging_and_navigation_work() -> None:
    """Кнопки страниц: до 10 шагов, стрелки вправо/влево, переходы по соседним шагам."""
    from agent.faq import FAQService
    from agent.schemas import AgentState

    class ManyStepsStore(FakeFAQStore):
        def get_process_tree(self, process_id: int) -> dict[str, Any]:
            tree = super().get_process_tree(process_id)
            tree["steps"] = [
                {
                    "id": 1000 + index,
                    "order_number": index,
                    "title": f"Шаг {index}. Действие {index}",
                    "short_description": f"Описание шага {index}",
                    "content": f"1. Выполнить действие {index}.",
                    "previous_step_id": 1000 + index - 1 if index > 1 else None,
                    "next_step_id": 1000 + index + 1 if index < 12 else None,
                }
                for index in range(1, 13)
            ]
            return tree

    with tempfile.TemporaryDirectory() as tmp:
        docs_dir = Path(tmp) / "docs"
        docs_dir.mkdir()
        store = ManyStepsStore(docs_dir=docs_dir, image_paths=[])
        embedder = FakeEmbedder({})
        settings = Settings(
            _env_file=None, docs_dir=docs_dir, embedding_query_cache_size=8,
            faq_min_similarity=0.65, faq_ambiguity_margin=0.03,
        )
        service = FAQService(settings, store=store, embedder=embedder)
        process_entry = service.create("Как выполнить процесс?", "Ответ процесса", process_id=PROCESS_ID)
        stale_step = service.create(
            "Как выполнить шаг 1?", "Старый ответ шага",
            process_id=PROCESS_ID, step_id=1001,
        )

        first = service.page(PROCESS_ID, 0)
        assert first.pages == 2 and first.page == 0, first
        assert len(first.buttons) == 11, first.buttons  # 10 шагов + стрелка вправо
        assert [btn.step_id for btn in first.buttons[:10]] == [1000 + i for i in range(1, 11)]
        assert all(btn.faq_id is None for btn in first.buttons[:10]), first.buttons
        assert first.buttons[-1].process_id == PROCESS_ID and first.buttons[-1].page == 1
        assert first.buttons[-1].label == "▶"

        second = service.page(PROCESS_ID, 1)
        assert second.pages == 2 and second.page == 1, second
        assert [btn.step_id for btn in second.buttons[:2]] == [1011, 1012]
        assert second.buttons[2].page == 0 and second.buttons[2].label == "◀"
        assert all(btn.label != "▶" for btn in second.buttons), second.buttons

        # из последней страницы запрос за пределами обрезается до последней
        clamped = service.page(PROCESS_ID, 99)
        assert clamped.page == 1, clamped.page

        opened_process = service.open(process_entry.id)
        assert opened_process.status == "success", opened_process
        assert len(opened_process.faq_buttons) == 11, opened_process.faq_buttons
        assert opened_process.content[0].content == "Ответ процесса"
        assert opened_process.faq_buttons[0].step_id == 1001
        assert opened_process.state.current_topic is not None
        assert opened_process.state.current_topic.process_id == PROCESS_ID

        # шаг не открывается как готовый FAQ — про шаги рассказывает LLM
        opened_step = service.open(stale_step.id)
        assert opened_step.status == "not_found", opened_step

        # страница с исключением текущего шага (для ответа по шагу)
        excluded = service.page(PROCESS_ID, 0, 1001)
        assert excluded.buttons[0].step_id == 1002
        assert excluded.buttons[-1].label == "▶" and excluded.buttons[-1].exclude_step_id == 1001

        # открытие отключённой/несуществующей записи — not_found
        service.update(process_entry.id, is_active=False)
        unavailable = service.open(process_entry.id)
        assert unavailable.status == "not_found" and "недоступен" in unavailable.message


@test
def api_opens_faq_by_button_and_returns_page_buttons() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings, store, embedder, service, router, doc_file = _fixture(Path(tmp))
        process_entry = service.create("Как выполнить процесс?", "Ответ процесса", process_id=PROCESS_ID)
        service.create(
            "Как выполнить первый шаг?", "Ответ первого шага", process_id=PROCESS_ID, step_id=STEP_1
        )
        service.create(
            "Как выполнить второй шаг?", "Ответ второго шага", process_id=PROCESS_ID, step_id=STEP_2
        )
        agent = _FakeDocAgent()
        app = build_app(agent=agent, settings=settings, router=router)
        with TestClient(app, headers={"X-API-Key": "test-router-key"}) as client:
            opened = client.post(
                "/process",
                json={"message": "", "faq_id": process_entry.id, "request_id": "req_btn"},
            )
            assert opened.status_code == 200, opened.text
            body = opened.json()
            assert body["status"] == "success", body
            assert body["routing"]["reason"] == "faq", body["routing"]
            assert body["routing"]["agent_called"] is False
            assert body["routing"]["faq_id"] == process_entry.id
            assert [btn["step_id"] for btn in body["faq_buttons"][:2]] == [STEP_1, STEP_2], body["faq_buttons"]
            assert all(btn["step_id"] is not None for btn in body["faq_buttons"])
            assert not agent.calls, agent.calls

            page = client.post("/faq/page", json={"process_id": PROCESS_ID, "page": 0})
            assert page.status_code == 200, page.text
            page_body = page.json()
            assert page_body["pages"] == 1 and page_body["process_id"] == PROCESS_ID, page_body
            assert len(page_body["buttons"]) == 2, page_body
            assert page_body["buttons"][0]["step_id"] == STEP_1, page_body

            missing = client.post("/process", json={"message": "", "faq_id": 9999})
            assert missing.status_code == 200, missing.text
            assert missing.json()["status"] == "not_found", missing.json()


@test
def api_faq_step_resolves_button_to_selected_step() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings, store, embedder, service, router, doc_file = _fixture(Path(tmp))
        calls: list[int] = []

        def resolver(step_id: int) -> SelectedStep:
            calls.append(step_id)
            if step_id != STEP_2:
                raise KeyError(step_id)
            return SelectedStep(
                process_id=PROCESS_ID, order_number=2, title="Шаг 2. Создать документ"
            )

        agent = _FakeDocAgent()
        app = build_app(
            agent=agent, settings=settings, router=router, step_resolver=resolver
        )
        with TestClient(app, headers={"X-API-Key": "test-router-key"}) as client:
            ok = client.post("/faq/step", json={"step_id": STEP_2})
            assert ok.status_code == 200, ok.text
            body = ok.json()
            assert body["process_id"] == PROCESS_ID and body["order_number"] == 2, body
            assert body["title"] == "Шаг 2. Создать документ"
            missing = client.post("/faq/step", json={"step_id": 999})
            assert missing.status_code == 404, missing.text
        assert calls == [STEP_2, 999], calls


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
