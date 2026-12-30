"""Тесты RAG-агента: анализ запроса, кнопки тем, блоки ответа, валидатор, стриминг.

Запуск:  .venv\\Scripts\\python tests\\test_agent.py
"""

from __future__ import annotations

import os

os.environ["OPIK_ENABLED"] = "false"

import asyncio
import json
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent.agent import DocAgent  # noqa: E402
from agent.config import AgentSettings  # noqa: E402
from agent.errors import AgentLLMError  # noqa: E402
from agent.llm import DeepSeekLLM  # noqa: E402
from agent.schemas import (  # noqa: E402
    AgentResponse,
    AgentState,
    ClarificationContext,
    CurrentTopic,
    ImageBlock,
    Message,
    ProcessRef,
    SelectedStep,
    SelectedTopic,
    StepOption,
    TextBlock,
)
from agent.stream_parser import StreamingResponseParser  # noqa: E402
from rag1c.config import Settings  # noqa: E402
from rag1c.embeddings import Embedder  # noqa: E402
from rag1c.retrieval import (  # noqa: E402
    RetrievalResult,
    RetrievedChunk,
    RetrievedImage,
    RetrievedProcess,
    RetrievedStep,
)

TESTS = []


def test(func):
    TESTS.append(func)
    return func


def _run(coro):
    return asyncio.run(coro)


@test
def stream_parser_handles_utf16_surrogates_across_chunks() -> None:
    # Эмодзи в JSON приходит парой UTF-16 surrogate escape, в том числе разорванной между чанками.
    bs = chr(92)
    raw = '{"status":"success","content":[{"type":"text","content":"Привет ' + bs + 'ud83d' + bs + 'ude00"}]}'
    parser = StreamingResponseParser()
    events = []
    half = raw.index(bs + "ud83d") + 7
    for chunk in (raw[:half], raw[half:]):
        events.extend(parser.feed(chunk))
    parser.finalize()
    result_text = "".join(e.get("text", "") for e in events if e["type"] == "text_delta")
    assert chr(0xFFFD) not in result_text, result_text
    assert "Привет" in result_text, result_text
    assert chr(0x1F600) in result_text, result_text


@test
def safe_path_rejects_traversal_outside_root() -> None:
    import tempfile
    from agent.paths import safe_path
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "root"
        root.mkdir()
        (root / "ok.docx").write_bytes(b"x")
        (Path(tmp) / "secret.docx").write_bytes(b"x")
        assert safe_path(root, "../secret.docx", suffixes={".docx"}) is None
        assert safe_path(root, "/etc/passwd", must_exist=False) is None
        assert safe_path(root, "ok.docx", suffixes={".docx"}) is not None


# ---------- заглушки ----------


def _analysis(**overrides) -> dict:
    payload = {
        "status": "answer",
        "clarification_message": None,
        "topic_options": [],
        "search_plan": {
            "depth": "step",
            "process_id": 4,
            "queries": ["как оформить производство"],
            "attach_document": False,
        },
    }
    if "search_plan" in overrides:
        sp = overrides.pop("search_plan")
        payload["search_plan"] = None if sp is None else {**payload["search_plan"], **sp}
    payload.update(overrides)
    return payload


def _answer(blocks: list[dict], status: str = "success") -> str:
    return json.dumps({"status": status, "content": blocks}, ensure_ascii=False)


class FakeLLM:
    """LLM-заглушка: LLM №1 (complete_json) и LLM №2 (stream_json) управляются из теста."""

    def __init__(self, analysis=None, answers: list[Any] | None = None, *, smalltalk: str = "Привет!") -> None:
        self.analysis = analysis if analysis is not None else [_analysis()]
        self.answers = answers if answers is not None else [
            _answer([{"type": "text", "content": "Ответ по документации."}])
        ]
        self.smalltalk = smalltalk
        self.analyzer_prompts: list[str] = []
        self.answer_prompts: list[str] = []
        self.smalltalk_prompts: list[str] = []
        self._analysis_idx = 0

    async def complete(self, system: str, user: str) -> str:
        self.smalltalk_prompts.append(user)
        return self.smalltalk

    async def complete_json(self, system: str, user: str) -> str:
        self.analyzer_prompts.append(user)
        idx = min(self._analysis_idx, len(self.analysis) - 1)
        self._analysis_idx += 1
        item = self.analysis[idx]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, (dict, list)):
            return json.dumps(item, ensure_ascii=False)
        return item

    async def stream_json(self, system: str, user: str):
        self.answer_prompts.append(user)
        idx = min(len(self.answer_prompts) - 1, len(self.answers) - 1)
        item = self.answers[idx]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, list):
            # список кусков (стриминг); элемент AgentLLMError поднимает ошибку посреди потока
            for part in item:
                if isinstance(part, Exception):
                    raise part
                yield part
            return
        text = str(item)
        for i in range(0, len(text), 7):
            yield text[i:i + 7]


class FakeRetrieval:
    """Заглушка retrieval: процесс 4 (шаги 41,42, картинки 101,102,103) и процесс 9 (шаг 91, картинка 201)."""

    def __init__(self, tmp: Path, *, empty: bool = False) -> None:
        images_dir = tmp / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        self.paths: dict[int, str] = {}
        for image_id in (101, 102, 103, 201):
            path = images_dir / f"img_{image_id}.png"
            path.write_bytes(b"png")
            self.paths[image_id] = str(path)
        self.calls: list[tuple[str, str, int | None]] = []
        self.empty = empty

    def _process4(self, depth: str, query: str) -> RetrievalResult:
        return RetrievalResult(
            status="success", depth=depth, query=query, message="Найдено", process_id=4,
            processes=[RetrievedProcess(4, "Производство без заказа", "Описание", "doc4.docx", "docs/doc4.docx", 0.9)],
            chunks=[RetrievedChunk(1, 41, 4, 1, "Открыть журнал Производство без заказа.", 0.9)],
            steps=[
                RetrievedStep(41, 4, 1, "Открыть журнал", None, "Открыть журнал.", None, 42, 0.9),
                RetrievedStep(42, 4, 2, "Создать документ", None, "Нажать Создать.", 41, None, 0.8),
            ],
            images=[
                RetrievedImage(101, 41, 1, self.paths[101], "Журнал", "Журнал", "Кнопка"),
                RetrievedImage(102, 42, 1, self.paths[102], "Кнопка Создать", "Создать", "Кнопка Создать"),
                RetrievedImage(103, 42, 2, self.paths[103], "Кнопка Создать", "Создать", "Кнопка Создать"),
            ],
            source_files=[],
        )

    def _process9(self, depth: str, query: str) -> RetrievalResult:
        return RetrievalResult(
            status="success", depth=depth, query=query, message="Найдено", process_id=9,
            processes=[RetrievedProcess(9, "Учет ТМЦ", "Описание", "doc9.docx", "docs/doc9.docx", 0.7)],
            chunks=[RetrievedChunk(2, 91, 9, 1, "Текст шага про ТМЦ", 0.7)],
            steps=[RetrievedStep(91, 9, 1, "Шаг про ТМЦ", None, "Текст шага про ТМЦ", None, None, 0.7)],
            images=[RetrievedImage(201, 91, 1, self.paths[201], "ТМЦ", "Склад", None)],
            source_files=[],
        )

    def __call__(self, query, depth="step", *, limit=None, min_similarity=None,
                 process_id=None, settings=None, embedder=None, store=None) -> RetrievalResult:
        self.calls.append((query, depth, process_id))
        if self.empty:
            return RetrievalResult(status="not_found", depth=depth, query=query,
                                   message="Ничего не найдено", process_id=process_id)
        if process_id == 4:
            return self._process4(depth, query)
        if process_id == 9:
            return self._process9(depth, query)
        if process_id == 7:
            return RetrievalResult(
                status="success", depth=depth, query=query, message="Найдено", process_id=7,
                processes=[RetrievedProcess(7, "Перемещение товаров", "Описание", "doc7.docx", "docs/doc7.docx", 0.8)],
                chunks=[RetrievedChunk(3, 71, 7, 1, "Создать перемещение товара", 0.8)],
                steps=[RetrievedStep(71, 7, 1, "Создать перемещение", None, "Создать перемещение товара", None, None, 0.8)],
                images=[], source_files=[],
            )
        if process_id is not None:
            return RetrievalResult(status="not_found", depth=depth, query=query,
                                   message="Ничего не найдено", process_id=process_id)
        result4 = self._process4(depth, query)
        result9 = self._process9(depth, query)
        result4.processes.append(result9.processes[0])
        result4.chunks.extend(result9.chunks)
        result4.steps.extend(result9.steps)
        result4.images.extend(result9.images)
        return result4


CATALOG = [
    ProcessRef(id=4, title="Производство без заказа"),
    ProcessRef(id=9, title="Учет ТМЦ"),
    ProcessRef(id=7, title="Перемещение товаров"),
]


FAKE_STEP_ITEMS = {
    4: [
        StepOption(process_id=4, order_number=1, title="Шаг 1. Открыть журнал"),
        StepOption(process_id=4, order_number=2, title="Шаг 2. Создать документ"),
        StepOption(process_id=4, order_number=3, title="Шаг 3. Заполнить шапку"),
    ],
    9: [
        StepOption(process_id=9, order_number=1, title="Шаг 1. Шаг про ТМЦ"),
    ],
    7: [
        StepOption(process_id=7, order_number=1, title="Шаг 1. Создать перемещение"),
    ],
}


def _agent(tmp: Path, llm: FakeLLM, retrieval: FakeRetrieval | None = None) -> DocAgent:
    import agent.executor as _executor
    import agent.faq as _faq
    import agent.validation as _validation
    _executor.PROJECT_ROOT = tmp
    _validation.PROJECT_ROOT = tmp
    _faq.PROJECT_ROOT = tmp
    return DocAgent(
        settings=Settings(),
        agent_settings=AgentSettings(_env_file=None, deepseek_api="test", opik_enabled=False, llm_max_retries=0),
        llm=llm,
        retrieval=retrieval or FakeRetrieval(tmp),
        process_catalog=lambda: list(CATALOG),
        process_steps=lambda process_id: list(FAKE_STEP_ITEMS.get(process_id, [])),
    )


async def _events(agent: DocAgent, message: str, **kwargs) -> tuple[list[dict], Any]:
    events: list[dict] = []
    result = None
    async for event in agent.process_message_stream(message, **kwargs):
        events.append(event)
        if event.get("type") == "result":
            result = event["result"]
    from agent.schemas import AgentResult
    assert result is not None
    return events, AgentResult.model_validate(result)


# ---------- тесты ----------


@test
def plain_answer_without_images() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM()
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("Как оформить производство?", state={}))
    assert result.status == "success", result
    assert [type(b).__name__ for b in result.content] == ["TextBlock"], result.content
    assert result.content[0].content == "Ответ по документации."
    assert result.images == []
    assert result.topic_options == []
    assert retrieval.calls and retrieval.calls[0][2] == 4


@test
def answer_with_single_image_and_text_order() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(answers=[_answer([
            {"type": "image", "image_id": 101},
            {"type": "text", "content": "Откройте журнал Производство без заказа."},
        ])])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        events, result = _run(_events(agent, "Как открыть журнал?"))
    assert result.status == "success", result
    kinds = [e["type"] for e in events if e["type"] != "result"]
    assert kinds[0] == "image" and "text_delta" in kinds and kinds[-1] == "text_end", kinds
    assert [type(b).__name__ for b in result.content] == ["ImageBlock", "TextBlock"]
    assert [m.image_id for m in result.images] == [101]
    assert Path(result.images[0].path).is_absolute()


@test
def instruction_with_several_images_and_texts() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(answers=[_answer([
            {"type": "image", "image_id": 101},
            {"type": "text", "content": "Откройте журнал."},
            {"type": "image", "image_id": 102},
            {"type": "text", "content": "Нажмите Создать."},
        ])])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        events, result = _run(_events(agent, "Как создать производство?"))
    kinds = [e["type"] for e in events if e["type"] != "result"]
    # image → текст блока 1 → image → текст блока 2
    assert kinds[0] == "image"
    first_text_end = kinds.index("text_end")
    second_image = kinds.index("image", 1)
    assert first_text_end < second_image, kinds
    assert kinds.count("text_start") == 2 and kinds.count("text_end") == 2, kinds
    assert [type(b).__name__ for b in result.content] == ["ImageBlock", "TextBlock", "ImageBlock", "TextBlock"]
    assert [m.image_id for m in result.images] == [101, 102]


@test
def images_with_identical_descriptions_are_distinguished_by_id() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(answers=[_answer([
            {"type": "image", "image_id": 102},
            {"type": "text", "content": "Это первая кнопка."},
            {"type": "image", "image_id": 103},
            {"type": "text", "content": "Это вторая кнопка."},
        ])])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("Покажи кнопки"))
        # в промпте LLM есть оба id с одинаковым описанием
        prompt = llm.answer_prompts[0]
        assert "101" in prompt and "102" in prompt and "103" in prompt
    assert [m.image_id for m in result.images] == [102, 103]
    assert [m.path for m in result.images][0] != [m.path for m in result.images][1]


@test
def invalid_image_id_is_dropped_and_retried_when_nothing_left() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(answers=[_answer([
            {"type": "image", "image_id": 999},
            {"type": "image", "image_id": 101},
            {"type": "image", "image_id": 101},  # дубль
            {"type": "text", "content": "Текст остаётся."},
        ])])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("вопрос"))
        assert [m.image_id for m in result.images] == [101]
        assert result.status == "success"

        llm2 = FakeLLM(answers=[_answer([{"type": "image", "image_id": 999}])])
        agent2 = _agent(Path(tmp), llm2, retrieval)
        result2 = _run(agent2.process_message("вопрос"))
        assert result2.status == "not_found", result2
        assert result2.images == [] and result2.content == []
        assert len(llm2.answer_prompts) == 2, llm2.answer_prompts


@test
def image_from_other_process_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(answers=[_answer([
            {"type": "image", "image_id": 201},  # процесс 9, а поиск шёл по процессу 4
            {"type": "text", "content": "Только текст."},
        ])])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("вопрос"))
    assert result.status == "success"
    assert result.images == []
    assert [type(b).__name__ for b in result.content] == ["TextBlock"]


@test
def clarification_returns_valid_topic_options_without_search() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(analysis=[_analysis(
            status="clarification",
            clarification_message="Уточните тему",
            search_plan=None,
            topic_options=[
                {"process_id": 4, "title": "Производство без заказа"},
                {"process_id": 999, "title": "Придуманный процесс"},
                {"process_id": 9, "title": "Учет ТМЦ"},
                {"process_id": 4, "title": "Дубликат"},
            ],
        )])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("как это сделать?"))
    assert result.status == "clarification", result
    assert result.message == "Уточните тему"
    assert [(o.process_id, o.title) for o in result.topic_options] == [
        (4, "Производство без заказа"), (9, "Учет ТМЦ"),
    ]
    assert retrieval.calls == []
    assert llm.answer_prompts == []


@test
def clarification_without_valid_options_falls_back_to_search() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(analysis=[_analysis(
            status="clarification",
            clarification_message="Неясно",
            search_plan=None,
            topic_options=[{"process_id": 999, "title": "Нет такого"}],
        )])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("как списать материалы?"))
    assert result.status == "success", result
    assert retrieval.calls and retrieval.calls[0][0] == "как списать материалы?"


@test
def selected_topic_from_button_is_applied() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(analysis=[_analysis(
            search_plan={"process_id": None, "queries": ["добавить продукцию"]},
        )])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message(
            "Как добавить продукцию?",
            selected_topic={"process_id": 4, "title": "Производство без заказа"},
        ))
    assert result.status == "success", result
    assert "Производство без заказа" in llm.analyzer_prompts[0]
    assert retrieval.calls[0][2] == 4
    assert result.state.current_topic is not None
    assert result.state.current_topic.process_id == 4
    assert result.state.current_topic.title == "Производство без заказа"


@test
def custom_topic_text_is_analyzed_with_clarification_context() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(analysis=[_analysis(
            search_plan={"process_id": 7, "queries": ["перемещение товара"]},
        )])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        ctx = ClarificationContext(
            original_message="как это сделать?",
            clarification_message="Уточните тему",
            topic_options=[{"process_id": 4, "title": "Производство без заказа"}],
        )
        result = _run(agent.process_message(
            "Меня интересует оформление перемещения товара",
            history=[Message(role="user", content="как это сделать?"),
                     Message(role="assistant", content="Уточните тему")],
            clarification=ctx,
        ))
    prompt = llm.analyzer_prompts[0]
    assert "как это сделать?" in prompt and "перемещения товара" in prompt
    assert "Уточните тему" in prompt
    assert result.status == "success", result
    assert result.state.current_topic.process_id == 7


@test
def new_full_question_during_clarification_is_not_forced_to_old_topic() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(analysis=[_analysis(
            search_plan={"process_id": 9, "queries": ["учесть тмц"]},
        )])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        ctx = ClarificationContext(
            original_message="непонятно",
            clarification_message="Уточните",
            topic_options=[{"process_id": 4, "title": "Производство без заказа"}],
        )
        result = _run(agent.process_message(
            "Как учесть ТМЦ?",
            state={"current_topic": {"title": "Производство без заказа", "process_id": 4}},
            clarification=ctx,
        ))
    assert result.state.current_topic.process_id == 9
    assert retrieval.calls and retrieval.calls[0][2] == 9


@test
def streaming_multiple_text_blocks() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(answers=[_answer([
            {"type": "text", "content": "Первый блок."},
            {"type": "text", "content": "Второй блок."},
        ])])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        events, result = _run(_events(agent, "вопрос"))
    kinds = [e["type"] for e in events if e["type"] != "result"]
    assert kinds.count("text_start") == 2 and kinds.count("text_end") == 2, kinds
    deltas = [e["text"] for e in events if e["type"] == "text_delta"]
    assert "".join(deltas) == "Первый блок.Второй блок.", deltas
    assert [b.content for b in result.content] == ["Первый блок.", "Второй блок."]


@test
def streaming_error_mid_text_returns_partial_not_found() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        raw = _answer([{"type": "text", "content": "Длинный текст ответа, который не успел сгенерироваться."}])
        first, rest = raw[:140], raw[140:]
        # гарантируем, что в первых 60 символах уже есть начало текста
        llm = FakeLLM(answers=[[first, AgentLLMError("обрыв соединения"), rest]])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        events, result = _run(_events(agent, "вопрос"))
    kinds = [e["type"] for e in events]
    assert "text_start" in kinds or result.status == "not_found"
    assert result.status == "not_found", result
    assert result.message.strip()
    # повтор не запускался, так как часть ответа уже ушла
    assert len(llm.answer_prompts) == 1, llm.answer_prompts


@test
def empty_rag_returns_not_found_without_second_llm_call() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM()
        retrieval = FakeRetrieval(Path(tmp), empty=True)
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("непонятный вопрос"))
    assert result.status == "not_found", result
    assert result.images == [] and result.attachments == [] and result.content == []
    assert llm.answer_prompts == []
    # сначала поиск по процессу из плана, затем глобальный fallback
    assert [call[2] for call in retrieval.calls] == [4, None], retrieval.calls
    assert "не удалось найти" in result.message.lower()


@test
def empty_text_block_and_too_long_text_are_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(answers=[
            _answer([{"type": "text", "content": "   "}]),
            _answer([{"type": "text", "content": "x" * 4100}]),
        ])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("вопрос"))
        assert result.status == "not_found", result
        assert len(llm.answer_prompts) == 2

        llm2 = FakeLLM(answers=[_answer([{"type": "text", "content": "x" * 4100}])])
        agent2 = _agent(Path(tmp), llm2, retrieval)
        result2 = _run(agent2.process_message("вопрос"))
        assert result2.status == "not_found", result2


@test
def analyzer_invalid_json_retried_once() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(analysis=["не JSON", _analysis()])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("Как оформить производство?"))
    assert result.status == "success", result
    assert len(llm.analyzer_prompts) == 2, llm.analyzer_prompts


@test
def analyzer_smalltalk_answer_avoids_second_llm_call() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(
            analysis=[_analysis(
                status="no_rag", search_plan=None, topic_options=[],
                answer="Здравствуйте! Чем помочь по 1С:ERP?",
            )],
            smalltalk="НЕ ДОЛЖНО ВЫЗЫВАТЬСЯ",
        )
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        events, result = _run(_events(agent, "Привет"))
    assert result.status == "success"
    assert result.state.current_topic is None
    assert retrieval.calls == []
    assert llm.smalltalk_prompts == [], llm.smalltalk_prompts
    assert [b.content for b in result.content if isinstance(b, TextBlock)] == [
        "Здравствуйте! Чем помочь по 1С:ERP?"
    ]


@test
def smalltalk_clears_topic_and_streams_text() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(analysis=[_analysis(status="no_rag", search_plan=None, topic_options=[])],
                      smalltalk="ERP — это система управления предприятием.")
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        events, result = _run(_events(
            agent, "Что такое ERP?",
            state={"current_topic": {"title": "Производство без заказа", "process_id": 4}},
        ))
    assert result.status == "success"
    assert result.state.current_topic is None
    assert retrieval.calls == []
    assert [b.content for b in result.content if isinstance(b, TextBlock)] == [
        "ERP — это система управления предприятием."
    ]


@test
def hidden_history_limit_passed_to_analyzer() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM()
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"сообщение-{i}"} for i in range(30)]
        _run(agent.process_message("вопрос", history=history))
    prompt = llm.analyzer_prompts[0]
    assert "сообщение-29" in prompt
    assert "сообщение-0" not in prompt, "история должна обрезаться до HISTORY_LIMIT"


@test
def buttons_limit_is_ten() -> None:
    from agent.validation import validate_agent_response
    response = AgentResponse(
        status="clarification",
        content=[TextBlock(content="Уточните")],
        options=[f"Вариант {i}" for i in range(12)],
    )
    validated = validate_agent_response(response, {})
    assert validated.options == [f"Вариант {i}" for i in range(10)], validated.options


@test
def stream_parser_handles_chunk_boundaries_and_escapes() -> None:
    raw = _answer([
        {"type": "text", "content": 'Строка с "кавычками" и \\путь\\n'}
    ])
    parser = StreamingResponseParser()
    events: list[dict] = []
    for ch in raw:  # по одному символу
        events.extend(parser.feed(ch))
    events.extend(parser.feed(""))
    parser.finalize()
    assert parser.status == "success"
    deltas = [e["text"] for e in events if e["type"] == "text_delta"]
    assert "".join(deltas) == 'Строка с "кавычками" и \\путь\\n', deltas
    assert [e for e in events if e["type"] == "text_end"][0]["text"] == 'Строка с "кавычками" и \\путь\\n'


@test
def validation_schema_discriminates_blocks() -> None:
    response = AgentResponse.model_validate({
        "status": "success",
        "content": [
            {"type": "image", "image_id": 1},
            {"type": "text", "content": "Текст"},
        ],
    })
    assert isinstance(response.content[0], ImageBlock)
    assert isinstance(response.content[1], TextBlock)


# ---------- запуск ----------



@test
def response_clarification_comes_with_follow_up_options() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        raw = json.dumps(
            {
                "status": "clarification",
                "content": [{"type": "text", "content": "Уточните, какой шаг вас интересует?"}],
                "options": ["Открыть журнал", "Заполнить шапку", "Открыть журнал", " "],
            },
            ensure_ascii=False,
        )
        llm = FakeLLM(answers=[raw])
        agent = _agent(Path(tmp), llm)
        events, result = _run(_events(agent, "Перемещение между складами"))
        assert result.status == "clarification", result
        assert result.message == "Уточните, какой шаг вас интересует?", result
        assert result.follow_up_options == ["Открыть журнал", "Заполнить шапку"], result.follow_up_options
        assert not any(e["type"] == "text_delta" for e in events), events


@test
def response_clarification_without_options_gets_step_buttons() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(answers=[_answer([{"type": "text", "content": "Какой шаг?"}], status="clarification")])
        agent = _agent(Path(tmp), llm)
        events, result = _run(_events(agent, "Как оформить производство без заказа?"))
        assert result.status == "clarification", result
        assert len(result.follow_up_options) >= 2, result.follow_up_options


@test
def selected_step_works_with_empty_history_and_returns_other_steps() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(answers=[_answer([{"type": "text", "content": "Нажмите Создать."}])])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message(
            "Вы выбрали шаг 2. Создать документ",
            history=[],
            state={},
            selected_step=SelectedStep(
                process_id=4, order_number=2, title="Шаг 2. Создать документ"
            ),
            clarification=ClarificationContext(
                original_message="Как создать документ?",
                clarification_message="Уточните шаг",
                topic_options=[{"process_id": 4, "title": "Производство без заказа"}],
            ),
        ))
    assert result.status == "success", result
    assert llm.analyzer_prompts == [], "LLM №1 не должен вызываться при выбранном шаге"
    assert retrieval.calls and retrieval.calls[0][2] == 4, retrieval.calls
    assert "Как создать документ?" in llm.answer_prompts[0]
    assert result.state.current_topic is not None and result.state.current_topic.process_id == 4
    assert [s.order_number for s in result.follow_up_steps] == [1, 3], result.follow_up_steps
    assert result.follow_up_options == ["Шаг 1. Открыть журнал", "Шаг 3. Заполнить шапку"]
    assert result.follow_up_steps[0].process_id == 4


@test
def free_text_success_returns_all_steps_except_current() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(answers=[_answer([{"type": "text", "content": "Нажмите Создать."}])])
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("Как создать документ?"))
    assert result.status == "success", result
    # верхний шаг execution — шаг 2 (similarity 0.8 у 42 выше 0.9? фактически 41 similarity 0.9)
    assert result.follow_up_steps, result.follow_up_steps
    assert all(step.process_id == 4 for step in result.follow_up_steps)
    assert len(result.follow_up_steps) == 2, result.follow_up_steps


@test
def overview_success_returns_even_current_step() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM(
            analysis=[_analysis(search_plan={"depth": "overview"})],
            answers=[_answer([{"type": "text", "content": "Описание процесса."}])],
        )
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        result = _run(agent.process_message("Что это за процесс?"))
    assert result.status == "success", result
    assert [s.order_number for s in result.follow_up_steps] == [1, 2, 3], result.follow_up_steps


@test
def prompt_history_is_trimmed_for_analyzer_and_answer() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        llm = FakeLLM()
        retrieval = FakeRetrieval(Path(tmp))
        agent = _agent(Path(tmp), llm, retrieval)
        history = [
            {
                "role": "user" if i % 2 == 0 else "assistant",
                "content": f"история-{i} " + ("x" * 1200),
            }
            for i in range(12)
        ]
        result = _run(agent.process_message("вопрос", history=history))
        assert result.status == "success", result
    analyzer_prompt = llm.analyzer_prompts[0]
    answer_prompt = llm.answer_prompts[0]
    for name, prompt in (("analyzer", analyzer_prompt), ("answer", answer_prompt)):
        assert "история-11" in prompt, name
        assert "история-0" not in prompt, f"{name}: старая история должна отбрасываться"
        assert "x" * 700 not in prompt, f"{name}: длинное сообщение должно обрезаться"
    assert len(analyzer_prompt) < 10000, len(analyzer_prompt)
    assert len(answer_prompt) < 14000, len(answer_prompt)


@test
def deepseek_llm_passes_max_tokens_limits() -> None:
    from types import SimpleNamespace

    settings = AgentSettings(
        _env_file=None, deepseek_api="test", opik_enabled=False,
        llm_max_tokens_analyzer=321, llm_max_tokens_answer=654, llm_max_tokens_smalltalk=123,
    )
    llm = DeepSeekLLM(settings)
    binds: list[dict[str, Any]] = []

    class Bound:
        async def ainvoke(self, messages):
            return SimpleNamespace(content='{"status": "answer"}', usage_metadata=None)

        async def astream(self, messages):
            yield SimpleNamespace(
                content='{"status": "success", "content": []}', usage_metadata=None
            )

    class Base:
        def bind(self, **kwargs):
            binds.append(kwargs)
            return Bound()

    llm._client = Base()
    raw = asyncio.run(llm.complete_json("s", "u"))

    async def consume() -> list[str]:
        return [piece async for piece in llm.stream_json("s", "u")]

    pieces = asyncio.run(consume())
    asyncio.run(llm.complete("s", "u"))
    assert raw.startswith("{"), raw
    assert pieces, pieces
    assert binds[0] == {"response_format": {"type": "json_object"}, "max_tokens": 321}, binds
    assert binds[1] == {"response_format": {"type": "json_object"}, "max_tokens": 654}, binds
    assert binds[2] == {"max_tokens": 123}, binds



class SlowLLM(FakeLLM):
    """Заглушка, которая считает одновременные вызовы LLM №1 и №2."""

    def __init__(self, *args, delay: float = 0.05, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.delay = delay
        self.analyzer_active = 0
        self.analyzer_max = 0
        self.answer_active = 0
        self.answer_max = 0
        self.answer_calls = 0

    async def complete_json(self, system: str, user: str) -> str:
        self.analyzer_active += 1
        self.analyzer_max = max(self.analyzer_max, self.analyzer_active)
        try:
            await asyncio.sleep(self.delay)
            return await super().complete_json(system, user)
        finally:
            self.analyzer_active -= 1

    async def stream_json(self, system: str, user: str):
        self.answer_active += 1
        self.answer_max = max(self.answer_max, self.answer_active)
        self.answer_calls += 1
        try:
            await asyncio.sleep(self.delay)
            async for part in super().stream_json(system, user):
                yield part
                await asyncio.sleep(0)
        finally:
            self.answer_active -= 1


class FailingOnceStreamLLM(SlowLLM):
    """Первый stream_json падает, чтобы проверить освобождение семафора."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fail_remaining = 2

    async def stream_json(self, system: str, user: str):
        if self.fail_remaining > 0:
            self.fail_remaining -= 1
            self.answer_active += 1
            self.answer_max = max(self.answer_max, self.answer_active)
            self.answer_calls += 1
            try:
                await asyncio.sleep(self.delay)
                raise AgentLLMError("временная ошибка LLM")
            finally:
                self.answer_active -= 1
        async for part in super().stream_json(system, user):
            yield part


def _limited_agent(tmp: Path, llm: FakeLLM) -> DocAgent:
    return DocAgent(
        settings=Settings(),
        agent_settings=AgentSettings(
            _env_file=None,
            deepseek_api="test",
            opik_enabled=False,
            llm_max_retries=0,
            llm_analyzer_max_concurrency=1,
            llm_answer_max_concurrency=1,
            message_timeout_seconds=10,
        ),
        llm=llm,
        retrieval=FakeRetrieval(tmp),
        process_catalog=lambda: list(CATALOG),
        process_steps=lambda process_id: list(FAKE_STEP_ITEMS.get(process_id, [])),
    )


@test
def doc_agent_limits_llm_concurrency_and_isolates_concurrent_chats() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            llm = SlowLLM(
                analysis=[
                    _analysis(search_plan={"process_id": 4}),
                    _analysis(search_plan={"process_id": 9}),
                ],
                answers=[
                    _answer([{"type": "text", "content": "Ответ для первого чата."}]),
                    _answer([{"type": "text", "content": "Ответ для второго чата."}]),
                ],
            )
            agent = _limited_agent(Path(tmp), llm)
            first, second = await asyncio.gather(
                agent.process_message(
                    "вопрос первого чата",
                    history=[Message(role="user", content="история первого чата")],
                ),
                agent.process_message(
                    "вопрос второго чата",
                    history=[Message(role="user", content="история второго чата")],
                ),
            )
            assert first.status == "success" and second.status == "success", (first, second)
            assert {first.message, second.message} == {
                "Ответ для первого чата.", "Ответ для второго чата."
            }, (first.message, second.message)
            assert llm.analyzer_max == 1, llm.analyzer_max
            assert llm.answer_max == 1, llm.answer_max
            assert llm.analyzer_active == 0 and llm.answer_active == 0
            assert any("вопрос первого чата" in p and "второго" not in p for p in llm.analyzer_prompts)
            assert any("вопрос второго чата" in p and "первого" not in p for p in llm.analyzer_prompts)
            first_prompt = next(p for p in llm.analyzer_prompts if "вопрос первого чата" in p)
            second_prompt = next(p for p in llm.analyzer_prompts if "вопрос второго чата" in p)
            assert "история первого чата" in first_prompt and "история второго чата" not in first_prompt
            assert "история второго чата" in second_prompt and "история первого чата" not in second_prompt

    _run(scenario())


@test
def doc_agent_releases_llm_gates_after_stream_error() -> None:
    async def scenario() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            llm = FailingOnceStreamLLM(
                analysis=[_analysis()],
                answers=[
                    _answer([{"type": "text", "content": "Ответ после ошибки."}]),
                ],
            )
            agent = _limited_agent(Path(tmp), llm)
            try:
                first = await agent.process_message("первый вопрос")
                assert first.status == "not_found", first.status
            except AgentLLMError:
                pass
            assert llm.answer_active == 0, "семафор ответа должен освобождаться при ошибке"
            second = await agent.process_message("второй вопрос")
            assert second.status == "success", second
            assert llm.answer_active == 0 and llm.answer_max == 1, (llm.answer_active, llm.answer_max)
            assert llm.answer_calls >= 3, llm.answer_calls

    _run(scenario())




class _SlowEncodeModel:
    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def encode(self, texts, **kwargs):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            time.sleep(0.05)
            return np.ones((len(texts), 4), dtype=np.float32)
        finally:
            with self.lock:
                self.active -= 1


@test
def embedder_limits_concurrent_encode_calls() -> None:
    settings = Settings(
        embedding_model="test",
        embedding_dim=4,
        embedding_max_concurrency=1,
        embedding_query_cache_size=0,
    )
    embedder = Embedder(settings)
    model = _SlowEncodeModel()
    embedder._model = model
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(embedder.embed_documents, ["a", "b"])
        second = pool.submit(embedder.embed_documents, ["c"])
        first.result(timeout=5)
        second.result(timeout=5)
    assert model.max_active == 1, model.max_active
    assert model.active == 0
    assert embedder.embed_documents(["d"]).shape == (1, 4)



@test
def stream_parser_ignores_service_words_inside_text() -> None:
    content = 'Поле status: "success", а type = content и лишние {скобки} [массив].'
    raw = json.dumps(
        {"status": "success", "content": [{"type": "text", "content": content}]},
        ensure_ascii=False,
    )
    parser = StreamingResponseParser()
    events: list[dict] = []
    for char in raw:
        events.extend(parser.feed(char))
    parser.finalize()
    deltas = "".join(e.get("text", "") for e in events if e["type"] == "text_delta")
    assert deltas == content, deltas
    assert [e["status"] for e in events if e["type"] == "status"] == ["success"]


@test
def invalid_selected_topic_is_ignored_and_valid_uses_catalog_title() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clarification = {
            "status": "clarification",
            "clarification_message": "Уточните тему",
            "topic_options": [{"process_id": 4, "title": "Производство без заказа"}],
            "search_plan": None,
        }
        llm = FakeLLM(analysis=[clarification, clarification])
        agent = _agent(Path(tmp), llm)
        result = _run(agent.process_message(
            "Как это сделать?",
            state={},
            selected_topic={"process_id": 999, "title": "Взлом"},
        ))
        assert result.status == "clarification", result
        assert all("Взлом" not in prompt for prompt in llm.analyzer_prompts)

        llm2 = FakeLLM(analysis=[_analysis(search_plan={"process_id": 4})])
        agent2 = _agent(Path(tmp), llm2)
        result2 = _run(agent2.process_message(
            "вопрос",
            state={},
            selected_topic={"process_id": 4, "title": "Подменённое название"},
        ))
        assert result2.status == "success", result2
        assert result2.state.current_topic is not None
        assert result2.state.current_topic.title == "Производство без заказа"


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
            import traceback
            traceback.print_exc()
            print(f"FAIL {func.__name__}: {type(exc).__name__}: {exc}")
        else:
            print(f"PASS {func.__name__}")
    print(f"\nИтого: {len(TESTS) - failed} из {len(TESTS)} проверок пройдено")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
