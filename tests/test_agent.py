"""Тесты диалогового агента (offline: заглушки LLM и retrieval, без БД и сети).

Запуск:  .venv\\Scripts\\python tests\\test_agent.py

Сценарии:
  1.  Вопрос по конкретному процессу (шаг/детально) — ответ по найденным материалам, тема в state.
  2.  Первый общий вопрос (overview, процесс не определён) — глобальный поиск по всем процессам.
  3.  Уточняющий вопрос — нужен уточняющий вопрос (без поиска и без LLM №2).
  4.  Уточняющий ответ пользователя после уточнения — поиск в рамках выбранного процесса.
  5.  Follow-up вопрос по текущей теме — сохраняется тема и process_id.
  6.  Смена темы — state обновляется на новый процесс.
  7.  Вопрос без RAG (приветствие) — ответ без поиска по документации.
  8.  Несколько запросов в плане — объединение результатов без дублей.
  9.  Ничего не найдено — статус not_found, понятное сообщение, без LLM №2 (включая повторный
      глобальный поиск, когда в рамках выбранного процесса ничего не нашлось).
  10. Некорректный JSON от LLM №1 — повтор запроса (repair) и успешный ответ.
  11. Некорректный process_id от LLM №1 — игнорируется, поиск глобальный.
  12. Пустое сообщение — ValueError.
  13. Ошибка LLM №1 после повтора — AgentLLMError.
  14. Лимит вложений (изображений/исходных файлов) — не больше настроенного.
  15. Сброс темы (reset_topic) на общем вопросе вне темы.
  16. Новая тема без процесса не наследует старый process_id — поиск глобальный.
  17. В рамках процесса ничего не нашлось — повторный поиск по всей документации и уточнение темы.
  18. LLM №2 не нашла ответ в материалах (found=false) — not_found без вложений.
  19. Пути вложений — абсолютные (картинки от корня проекта, документы от каталога документации).
"""

from __future__ import annotations

import os

# Тесты не должны отправлять трассировку Opik в реальный проект.
os.environ["OPIK_ENABLED"] = "false"

import asyncio
import json
import sys
from contextlib import contextmanager
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from agent import (  # noqa: E402
    AgentLLMError,
    AgentResult,
    AgentSettings,
    DocAgent,
    ProcessRef,
)
from agent import catalog as catalog_module  # noqa: E402
from agent.executor import ExecutionResult, format_retrieved_materials  # noqa: E402
from agent.prompts import ANALYZER_SYSTEM  # noqa: E402
from rag1c.config import PROJECT_ROOT as RAG_PROJECT_ROOT  # noqa: E402
from rag1c.config import Settings  # noqa: E402
from rag1c.retrieval import (  # noqa: E402
    RetrievalResult,
    RetrievedChunk,
    RetrievedImage,
    RetrievedProcess,
    RetrievedStep,
    SourceFile,
)

TESTS = []


def test(func):
    TESTS.append(func)
    return func


# ---------- заглушки ----------


class FakeLLM:
    """Детерминированная заглушка LLM (очереди ответов по ролям вызовов).

    `complete_json` с системным промптом анализатора (`ANALYZER_SYSTEM`) берёт ответы из
    `json_responses`, `complete_json` для ответа пользователю — из `answers`, `complete`
    (ответ без поиска по документации) — из `texts`.
    """

    def __init__(
        self,
        json_responses: list[str],
        answers: list[str] | None = None,
        texts: list[str] | None = None,
    ) -> None:
        self.json_responses = list(json_responses)
        self.answers = list(answers) if answers is not None else [answer_json()]
        self.texts = list(texts or ["Здравствуйте! Задайте вопрос по документации 1С:ERP."])
        self.json_prompts: list[str] = []
        self.answer_prompts: list[str] = []
        self.text_prompts: list[str] = []

    async def complete_json(self, system: str, user: str) -> str:
        if system == ANALYZER_SYSTEM:
            self.json_prompts.append(user)
            if not self.json_responses:
                raise AssertionError("неожиданный дополнительный вызов LLM (план поиска)")
            return self.json_responses.pop(0)
        self.answer_prompts.append(user)
        if not self.answers:
            raise AssertionError("неожиданный дополнительный вызов LLM (ответ)")
        return self.answers.pop(0)

    async def complete(self, system: str, user: str) -> str:
        self.text_prompts.append(user)
        if not self.texts:
            raise AssertionError("неожиданный дополнительный вызов LLM (текст)")
        return self.texts.pop(0)


class FakeRetrieval:
    """Заглушка retrieval: записывает вызовы и возвращает заранее заданный результат."""

    def __init__(self, result_factory) -> None:
        self.calls: list[dict] = []
        self._result_factory = result_factory

    def __call__(self, query, depth, *, limit=None, process_id=None, settings=None, **kwargs):
        self.calls.append({"query": query, "depth": depth, "process_id": process_id})
        return self._result_factory(query, depth, process_id)


CATALOG = [
    ProcessRef(id=4, title="Производство без заказа"),
    ProcessRef(id=10, title="Закрытие месяца"),
    ProcessRef(id=13, title="Оприходование товаров"),
]


def plan_json(**overrides) -> str:
    payload = {
        "needs_rag": True,
        "needs_clarification": False,
        "clarification_question": None,
        "reset_topic": False,
        "current_topic": {"title": "Производство без заказа", "process_id": 4},
        "depth": "step",
        "attach_document": False,
        "process_id": 4,
        "queries": ["как добавить продукцию в производство без заказа"],
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


def answer_json(text: str = "Ответ консультанта.", *, found: bool = True) -> str:
    """JSON-ответ LLM №2: найден ли ответ в документации и его текст."""
    return json.dumps({"found": found, "answer": text}, ensure_ascii=False)


def docs_abs_path(relative: str) -> str:
    """Абсолютный путь к документу в каталоге документации (как отдают вложения)."""
    return str((Settings().docs_dir / relative).resolve())


def make_result(
    status: str = "success",
    *,
    depth: str = "step",
    process_id: int | None = 4,
    message: str = "ok",
    processes: list[RetrievedProcess] | None = None,
    chunks: list[RetrievedChunk] | None = None,
    steps: list[RetrievedStep] | None = None,
    images: list[RetrievedImage] | None = None,
    source_files: list[SourceFile] | None = None,
) -> RetrievalResult:
    return RetrievalResult(
        status=status,
        depth=depth,
        query="q",
        message=message,
        process_id=process_id,
        processes=processes if processes is not None else [],
        chunks=chunks or [],
        steps=steps or [],
        images=images or [],
        source_files=source_files or [],
    )


def sample_process(process_id: int = 4, title: str = "Производство без заказа") -> RetrievedProcess:
    return RetrievedProcess(
        id=process_id,
        title=title,
        description="Описание процесса",
        source_file_name="Производство без заказа.docx",
        source_file_path="ERP/Производство без заказа.docx",
        similarity=0.88,
    )


def sample_files(count: int = 1) -> list[SourceFile]:
    return [
        SourceFile(
            process_id=4,
            source_file_name=f"Производство без заказа {i}.docx",
            source_file_path=f"ERP/Производство без заказа {i}.docx",
        )
        for i in range(1, count + 1)
    ]


def sample_images(count: int = 1) -> list[RetrievedImage]:
    return [
        RetrievedImage(
            id=i,
            step_id=1,
            order_number=i,
            image_path=f"images/img{i}.png",
            description=f"описание {i}",
            caption=f"подпись {i}",
            highlights=[],
        )
        for i in range(1, count + 1)
    ]


def make_agent(
    llm: FakeLLM,
    retrieval: FakeRetrieval,
    *,
    agent_settings: AgentSettings | None = None,
) -> DocAgent:
    return DocAgent(
        settings=Settings(),
        agent_settings=agent_settings or AgentSettings(),
        llm=llm,
        retrieval=retrieval,
        process_catalog=lambda: list(CATALOG),
    )


def run(agent: DocAgent, message: str, history=None, state=None) -> AgentResult:
    return asyncio.run(agent.process_message(message, history=history, state=state))


# ---------- 1. вопрос по конкретному процессу ----------


@test
def test_question_about_process() -> None:
    llm = FakeLLM([plan_json()], [answer_json("Чтобы добавить продукцию, откройте документ производства.")])
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth,
            process_id=process_id,
            processes=[sample_process()],
            chunks=[
                RetrievedChunk(
                    id=7,
                    step_id=1,
                    process_id=4,
                    order_number=1,
                    content="Нажмите «Добавить» и выберите продукцию.",
                    similarity=0.8,
                )
            ],
            source_files=sample_files(),
        )
    )
    agent = make_agent(llm, retrieval)

    result = run(agent, "Как добавить продукцию в производство без заказа?")

    assert result.status == "success", result.status
    assert result.message == "Чтобы добавить продукцию, откройте документ производства."
    assert result.state.current_topic is not None
    assert result.state.current_topic.process_id == 4
    assert result.state.current_topic.title == "Производство без заказа"
    # retrieval вызван с процессом и глубиной из плана
    assert retrieval.calls == [
        {"query": "как добавить продукцию в производство без заказа", "depth": "step", "process_id": 4}
    ]
    # промпт ответа содержит найденные материалы, а не только вопрос
    assert "Нажмите «Добавить»" in llm.answer_prompts[0]
    # вопрос про шаг (depth="step") — исходный документ не прикладывается
    assert not any(a.type == "file" for a in result.attachments)


@test
def test_overview_question_attaches_source_document() -> None:
    """Вопрос о процессе в целом (attach_document=True) — документ приложен, путь абсолютный."""
    llm = FakeLLM(
        [plan_json(depth="overview", attach_document=True, queries=["как оформить производство без заказа"])],
        [answer_json("Процесс нужен, чтобы оформить производство без заказа.")],
    )
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth,
            process_id=process_id,
            processes=[sample_process()],
            source_files=sample_files(),
        )
    )
    agent = make_agent(llm, retrieval)

    result = run(agent, "Расскажи про процесс «Производство без заказа»")

    assert result.status == "success"
    assert retrieval.calls[0]["depth"] == "overview"
    files = [a for a in result.attachments if a.type == "file"]
    assert len(files) == 1, files
    assert files[0].path == docs_abs_path("ERP/Производство без заказа 1.docx")
    assert files[0].description


@test
def test_follow_up_on_steps_does_not_attach_document() -> None:
    """Уточняющий вопрос по шагам в том же диалоге — документ процесса не прикладывается."""
    llm = FakeLLM(
        [plan_json(depth="overview", attach_document=False, queries=["шаги производства без заказа"])],
        [answer_json("Шаги процесса: ...")],
    )
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth,
            process_id=process_id,
            processes=[sample_process()],
            steps=[
                RetrievedStep(
                    id=1,
                    process_id=4,
                    order_number=1,
                    title="Шаг 1",
                    short_description="кратко",
                    content="Откройте документ",
                    previous_step_id=None,
                    next_step_id=None,
                    similarity=0.9,
                )
            ],
            images=sample_images(count=1),
            source_files=sample_files(),
        )
    )
    agent = make_agent(llm, retrieval)
    state = {"current_topic": {"title": "Производство без заказа", "process_id": 4}}

    result = run(agent, "А какие шаги нужно выполнить?", state=state)

    assert result.status == "success"
    assert not any(a.type == "file" for a in result.attachments), result.attachments
    # иллюстрации к найденным шагам остаются
    assert any(a.type == "image" for a in result.attachments)


# ---------- 2. общий вопрос без привязки к процессу ----------


@test
def test_general_question_global_search() -> None:
    llm = FakeLLM(
        [
            plan_json(
                depth="overview",
                process_id=None,
                current_topic=None,
                queries=["как оформить производство без заказа"],
            )
        ],
        [answer_json("Общее описание процесса.")],
    )
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth, process_id=process_id, processes=[sample_process()], source_files=sample_files()
        )
    )
    agent = make_agent(llm, retrieval)

    result = run(agent, "Как оформить производство без заказа?")

    assert result.status == "success"
    assert retrieval.calls[0]["depth"] == "overview"
    assert retrieval.calls[0]["process_id"] is None  # глобальный поиск
    assert "Общее описание процесса." == result.message


# ---------- 3. уточняющий вопрос ----------


@test
def test_clarification() -> None:
    llm = FakeLLM(
        [
            plan_json(
                needs_rag=False,
                needs_clarification=True,
                clarification_question="Уточните, какой документ вы оформляете?",
                current_topic=None,
                process_id=None,
                queries=[],
            )
        ],
        [],
    )
    retrieval = FakeRetrieval(lambda query, depth, process_id: make_result())
    agent = make_agent(llm, retrieval)

    result = run(agent, "У меня не получается")

    assert result.status == "clarification"
    assert result.message == "Уточните, какой документ вы оформляете?"
    assert retrieval.calls == [], "поиск не должен выполняться при уточнении"
    assert llm.answer_prompts == [], "LLM №2 не должна вызываться при уточнении"
    assert result.state.current_topic is None
    assert result.attachments == []


# ---------- 4. уточняющий ответ пользователя после уточнения ----------


@test
def test_user_answers_clarification() -> None:
    llm = FakeLLM([plan_json()], [answer_json("Инструкция по шагу.")])
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth, process_id=process_id, processes=[sample_process()], source_files=sample_files()
        )
    )
    agent = make_agent(llm, retrieval)
    history = [
        {"role": "user", "content": "У меня не получается"},
        {"role": "assistant", "content": "Уточните, какой документ вы оформляете?"},
    ]

    result = run(agent, "Документ производства без заказа", history=history)

    assert result.status == "success"
    assert result.state.current_topic.process_id == 4
    assert retrieval.calls[0]["process_id"] == 4
    # история попала в промпт анализатора
    assert "Уточните, какой документ вы оформляете?" in llm.json_prompts[0]


# ---------- 5. follow-up вопрос по текущей теме ----------


@test
def test_follow_up_keeps_topic() -> None:
    llm = FakeLLM([plan_json()], [answer_json("Настройка находится в разделе «Нормативы».")])
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth, process_id=process_id, processes=[sample_process()], source_files=sample_files()
        )
    )
    agent = make_agent(llm, retrieval)
    state = {"current_topic": {"title": "Производство без заказа", "process_id": 4}}
    history = [
        {"role": "user", "content": "Как добавить продукцию?"},
        {"role": "assistant", "content": "Нажмите «Добавить»."},
    ]

    result = run(agent, "А где это настроить?", history=history, state=state)

    assert result.status == "success"
    assert result.state.current_topic.title == "Производство без заказа"
    assert result.state.current_topic.process_id == 4
    assert retrieval.calls[0]["process_id"] == 4
    # состояние диалога передано в промпт анализатора
    assert "Производство без заказа" in llm.json_prompts[0]


# ---------- 6. смена темы ----------


@test
def test_topic_change() -> None:
    llm = FakeLLM(
        [
            plan_json(
                current_topic={"title": "Закрытие месяца", "process_id": 10},
                process_id=10,
                depth="overview",
                queries=["как закрыть месяц в 1С"],
            )
        ],
        [answer_json("Закрытие месяца выполняется через «Закрытие месяца».")],
    )
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth, process_id=process_id, processes=[sample_process(process_id)], source_files=sample_files()
        )
    )
    agent = make_agent(llm, retrieval)
    state = {"current_topic": {"title": "Производство без заказа", "process_id": 4}}

    result = run(agent, "А как закрыть месяц?", state=state)

    assert result.status == "success"
    assert result.state.current_topic.title == "Закрытие месяца"
    assert result.state.current_topic.process_id == 10
    assert retrieval.calls[0]["process_id"] == 10


# ---------- 7. вопрос без RAG ----------


@test
def test_smalltalk_without_rag() -> None:
    llm = FakeLLM(
        [
            plan_json(
                needs_rag=False,
                needs_clarification=False,
                clarification_question=None,
                queries=[],
            )
        ],
        texts=["Здравствуйте! Задайте вопрос по документации 1С:ERP."],
    )
    retrieval = FakeRetrieval(lambda query, depth, process_id: make_result())
    agent = make_agent(llm, retrieval)

    result = run(agent, "Привет")

    assert result.status == "success"
    assert result.message.startswith("Здравствуйте!")
    assert retrieval.calls == [], "приветствие не требует поиска"
    assert result.attachments == []


# ---------- 8. несколько запросов в плане ----------


@test
def test_multiple_queries_merge() -> None:
    llm = FakeLLM(
        [plan_json(depth="overview", attach_document=True, queries=["добавить продукцию", "указать количество продукции"])],
        [answer_json("Ответ по двум запросам.")],
    )

    def factory(query, depth, process_id):
        return make_result(
            depth=depth,
            process_id=process_id,
            processes=[sample_process()],  # один и тот же процесс в обоих выдачах
            steps=[
                RetrievedStep(
                    id=1,
                    process_id=4,
                    order_number=1,
                    title="Шаг 1",
                    short_description="кратко",
                    content="Добавьте продукцию",
                    previous_step_id=None,
                    next_step_id=None,
                    similarity=0.7 if "добавить" in query else 0.9,
                )
            ],
            source_files=sample_files(),
        )

    retrieval = FakeRetrieval(factory)
    agent = make_agent(llm, retrieval)

    result = run(agent, "Как добавить продукцию и указать количество?")

    assert result.status == "success"
    assert [c["query"] for c in retrieval.calls] == ["добавить продукцию", "указать количество продукции"]
    # результат объединён без дублей (документ процесса приложен один раз)
    assert len(result.attachments) == 1
    assert llm.answer_prompts  # ответ сформирован


# ---------- 9. ничего не найдено ----------


@test
def test_not_found() -> None:
    llm = FakeLLM([plan_json()], answers=[])
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            status="not_found",
            depth=depth,
            process_id=process_id,
            message="По запросу ... ничего не найдено.",
        )
    )
    agent = make_agent(llm, retrieval)

    result = run(agent, "Как приготовить борщ в 1С?")

    assert result.status == "not_found"
    assert "не удалось найти" in result.message
    assert llm.answer_prompts == [], "при отсутствии материалов LLM №2 не вызывается"
    assert result.attachments == []
    # тема из плана всё равно сохранена в state
    assert result.state.current_topic is not None


# ---------- 10. некорректный JSON от LLM №1 ----------


@test
def test_invalid_json_then_repair() -> None:
    llm = FakeLLM(["не JSON", plan_json()], [answer_json("Ответ после исправления.")])
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth, process_id=process_id, processes=[sample_process()], source_files=sample_files()
        )
    )
    agent = make_agent(llm, retrieval)

    result = run(agent, "Как добавить продукцию?")

    assert result.status == "success"
    assert result.message == "Ответ после исправления."
    assert len(llm.json_prompts) == 2
    assert "не JSON" not in llm.json_prompts[0]


# ---------- 11. некорректный process_id от LLM №1 ----------


@test
def test_unknown_process_id_ignored() -> None:
    llm = FakeLLM(
        [
            plan_json(
                process_id=999,
                current_topic={"title": "", "process_id": 999},
                queries=["как оформить производство без заказа"],
            )
        ],
        [answer_json("Ответ.")],
    )
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth, process_id=process_id, processes=[sample_process()], source_files=sample_files()
        )
    )
    agent = make_agent(llm, retrieval)

    result = run(agent, "Как оформить производство без заказа?")

    assert result.status == "success"
    assert retrieval.calls[0]["process_id"] is None, "неизвестный процесс → глобальный поиск"
    assert result.state.current_topic is None


# ---------- 12. пустое сообщение ----------


@test
def test_empty_message() -> None:
    llm = FakeLLM([], answers=[])
    retrieval = FakeRetrieval(lambda query, depth, process_id: make_result())
    agent = make_agent(llm, retrieval)

    try:
        run(agent, "   ")
    except ValueError as exc:
        assert "Пустое сообщение" in str(exc)
    else:
        raise AssertionError("ожидалось ValueError")


# ---------- 13. ошибка LLM №1 после повтора ----------


@test
def test_llm_error_after_retry() -> None:
    llm = FakeLLM(["не JSON", "снова не JSON"], answers=[])
    retrieval = FakeRetrieval(lambda query, depth, process_id: make_result())
    agent = make_agent(llm, retrieval)

    try:
        run(agent, "Как добавить продукцию?")
    except AgentLLMError:
        pass
    else:
        raise AssertionError("ожидалось AgentLLMError")
    assert retrieval.calls == []


# ---------- 14. лимит вложений ----------


@test
def test_attachment_limits() -> None:
    llm = FakeLLM([plan_json(depth="detail")], [answer_json("Подробный ответ.")])
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth,
            process_id=process_id,
            processes=[sample_process()],
            steps=[
                RetrievedStep(
                    id=1,
                    process_id=4,
                    order_number=1,
                    title="Шаг 1",
                    short_description="кратко",
                    content="Заполните поля",
                    previous_step_id=None,
                    next_step_id=None,
                    similarity=0.9,
                )
            ],
            images=sample_images(count=7),
            source_files=sample_files(count=5),
        )
    )
    agent_settings = AgentSettings(max_image_steps_in_answer=2, max_source_files_in_answer=2)
    agent = make_agent(llm, retrieval, agent_settings=agent_settings)

    result = run(agent, "Опиши детально, какие поля заполнить")

    images = [a for a in result.attachments if a.type == "image"]
    files = [a for a in result.attachments if a.type == "file"]
    assert len(images) == 7, "у шага 7 картинок — прикладываются все, шаг не обрезается"
    assert files == [], "на уточняющем вопросе (depth=\"detail\") документ не прикладывается"
    assert retrieval.calls[0]["depth"] == "detail"

    # тот же лимит документов работает для вопроса о процессе в целом
    llm_overview = FakeLLM(
        [plan_json(depth="overview", attach_document=True)], [answer_json("Обзор процесса.")]
    )
    overview_agent = make_agent(llm_overview, retrieval, agent_settings=agent_settings)
    overview_result = run(overview_agent, "Расскажи про процесс целиком")

    overview_files = [a for a in overview_result.attachments if a.type == "file"]
    assert len(overview_files) == 2, len(overview_files)


@test
def test_images_limited_by_number_of_steps() -> None:
    """Иллюстрации — у N самых релевантных шагов, у каждого шага все его картинки."""
    llm = FakeLLM([plan_json(depth="step")], [answer_json("Шаги процесса: ...")])

    def step(step_id: int, order: int, similarity: float) -> RetrievedStep:
        return RetrievedStep(
            id=step_id,
            process_id=4,
            order_number=order,
            title=f"Шаг {order}",
            short_description="кратко",
            content="текст шага",
            previous_step_id=None,
            next_step_id=None,
            similarity=similarity,
        )

    def image(image_id: int, step_id: int, order: int) -> RetrievedImage:
        return RetrievedImage(
            id=image_id,
            step_id=step_id,
            order_number=order,
            image_path=f"images/s{step_id}_{order}.png",
            description=f"шаг {step_id} рис {order}",
            caption=f"подпись {step_id}.{order}",
            highlights=None,
        )

    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth,
            process_id=process_id,
            steps=[step(1, 1, 0.6), step(2, 2, 0.9), step(3, 3, 0.8)],
            images=[
                image(1, 1, 1),
                image(2, 1, 2),
                image(3, 2, 1),
                image(4, 2, 2),
                image(5, 3, 1),
            ],
            source_files=sample_files(),
        )
    )
    agent = make_agent(llm, retrieval, agent_settings=AgentSettings(max_image_steps_in_answer=2))

    result = run(agent, "Какие шаги нужно выполнить?")

    descriptions = [a.description for a in result.attachments if a.type == "image"]
    # самые релевантные — шаги 2 (0.9) и 3 (0.8); у шага 2 обе его картинки, шаг 1 не попал
    assert descriptions == ["подпись 2.1", "подпись 2.2", "подпись 3.1"], descriptions


# ---------- 15. сброс темы на общем вопросе вне темы ----------


@test
def test_reset_topic_on_general_question() -> None:
    llm = FakeLLM(
        [
            plan_json(
                needs_rag=False,
                needs_clarification=False,
                clarification_question=None,
                reset_topic=True,
                current_topic={"title": "Производство без заказа", "process_id": 4},
                process_id=4,
                queries=[],
            )
        ],
        answers=[],
        texts=["Я помогаю только с вопросами по 1С:ERP."],
    )
    retrieval = FakeRetrieval(lambda query, depth, process_id: make_result())
    agent = make_agent(llm, retrieval)
    state = {"current_topic": {"title": "Производство без заказа", "process_id": 4}}

    result = run(agent, "Что такое ERP?", state=state)

    assert result.status == "success"
    assert result.state.current_topic is None, "reset_topic сбрасывает тему даже при заполненном current_topic"
    assert retrieval.calls == []


# ---------- 16. новая тема без процесса не наследует старый process_id ----------


@test
def test_new_topic_does_not_inherit_old_process() -> None:
    llm = FakeLLM(
        [
            plan_json(
                current_topic={"title": "Анализ остатков", "process_id": None},
                process_id=None,
                depth="overview",
                queries=["анализ остатков и доступности товаров"],
            )
        ],
        [answer_json("Остатки смотрят в отчёте «Остатки и доступность товаров».")],
    )
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth, process_id=process_id, processes=[sample_process(10)], source_files=sample_files()
        )
    )
    agent = make_agent(llm, retrieval)
    state = {"current_topic": {"title": "Производство без заказа", "process_id": 4}}

    result = run(agent, "Где посмотреть остатки?", state=state)

    assert result.status == "success"
    assert retrieval.calls[0]["process_id"] is None, "новая тема без процесса → глобальный поиск"
    assert result.state.current_topic.title == "Анализ остатков"
    assert result.state.current_topic.process_id is None


# ---------- 17. в рамках процесса ничего не нашлось → глобальный поиск ----------


@test
def test_scoped_search_empty_falls_back_to_global() -> None:
    llm = FakeLLM([plan_json(depth="overview", attach_document=True)], [answer_json("Остатки смотрят в отчёте «Остатки и доступность товаров».")])

    def factory(query, depth, process_id):
        if process_id == 4:
            return make_result(status="not_found", depth=depth, process_id=process_id)
        return make_result(
            depth=depth,
            process_id=None,
            processes=[sample_process(10, "Анализ остатков и доступности товаров")],
            source_files=sample_files(),
        )

    retrieval = FakeRetrieval(factory)
    agent = make_agent(llm, retrieval)
    state = {"current_topic": {"title": "Производство без заказа", "process_id": 4}}

    result = run(agent, "Где посмотреть остатки?", state=state)

    assert result.status == "success"
    assert [c["process_id"] for c in retrieval.calls] == [4, None]
    assert result.state.current_topic.title == "Анализ остатков и доступности товаров"
    assert result.state.current_topic.process_id == 10
    assert any(a.type == "file" for a in result.attachments)


# ---------- 18. LLM №2 не нашла ответ в найденных материалах ----------


@test
def test_answer_not_found_by_llm() -> None:
    llm = FakeLLM(
        [plan_json()],
        [answer_json("В документации нет информации о настройке прав доступа.", found=False)],
    )
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth, process_id=process_id, processes=[sample_process()], source_files=sample_files()
        )
    )
    agent = make_agent(llm, retrieval)

    result = run(agent, "Как настроить права доступа пользователей?")

    assert result.status == "not_found"
    assert result.message == "В документации нет информации о настройке прав доступа."
    assert result.attachments == [], "при found=false вложения не отдаются"


# ---------- 19. пути вложений абсолютные ----------


@test
def test_attachment_paths_are_absolute() -> None:
    llm = FakeLLM([plan_json(depth="overview", attach_document=True)], [answer_json("Ответ по шагам.")])
    retrieval = FakeRetrieval(
        lambda query, depth, process_id: make_result(
            depth=depth,
            process_id=process_id,
            processes=[sample_process()],
            steps=[
                RetrievedStep(
                    id=1,
                    process_id=4,
                    order_number=1,
                    title="Шаг 1",
                    short_description="кратко",
                    content=None,
                    previous_step_id=None,
                    next_step_id=None,
                    similarity=0.9,
                )
            ],
            images=sample_images(count=1),
            source_files=sample_files(count=1),
        )
    )
    agent = make_agent(llm, retrieval)

    result = run(agent, "Расскажи про процесс «Производство без заказа»")

    image = next(a for a in result.attachments if a.type == "image")
    file = next(a for a in result.attachments if a.type == "file")
    assert Path(image.path).is_absolute()
    assert Path(image.path) == (RAG_PROJECT_ROOT / "images/img1.png").resolve()
    assert Path(file.path).is_absolute()
    assert file.path == docs_abs_path("ERP/Производство без заказа 1.docx")


# ---------- 20. кэш каталога процессов ----------


@test
def test_process_catalog_is_cached() -> None:
    calls = {"count": 0}

    def fake_load(settings: Settings) -> list[ProcessRef]:
        calls["count"] += 1
        return list(CATALOG)

    original = catalog_module.load_process_catalog
    catalog_module.load_process_catalog = fake_load
    catalog_module.clear_process_catalog_cache()
    try:
        settings = Settings().model_copy(update={"catalog_ttl_seconds": 300.0})
        first = catalog_module.get_process_catalog(settings)
        second = catalog_module.get_process_catalog(settings)
        assert calls["count"] == 1, "каталог должен читаться из БД один раз"
        assert [r.id for r in first] == [r.id for r in second] == [4, 10, 13]
        # force=True перечитывает из БД
        catalog_module.get_process_catalog(settings, force=True)
        assert calls["count"] == 2, calls
        # сброс кэша — следующий запрос снова читает БД
        catalog_module.clear_process_catalog_cache()
        catalog_module.get_process_catalog(settings)
        assert calls["count"] == 3, calls
    finally:
        catalog_module.load_process_catalog = original
        catalog_module.clear_process_catalog_cache()


@test
def test_process_catalog_ttl_zero_disables_cache() -> None:
    calls = {"count": 0}

    def fake_load(settings: Settings) -> list[ProcessRef]:
        calls["count"] += 1
        return list(CATALOG)

    original = catalog_module.load_process_catalog
    catalog_module.load_process_catalog = fake_load
    catalog_module.clear_process_catalog_cache()
    try:
        settings = Settings().model_copy(update={"catalog_ttl_seconds": 0.0})
        catalog_module.get_process_catalog(settings)
        catalog_module.get_process_catalog(settings)
        assert calls["count"] == 2, calls
    finally:
        catalog_module.load_process_catalog = original
        catalog_module.clear_process_catalog_cache()


# ---------- 21. без дубля текста шагов и чанков в промпте ----------


@test
def test_materials_do_not_duplicate_step_text_in_chunks() -> None:
    execution = ExecutionResult(depth="step", process_id=4, status="success")
    execution.steps = [
        RetrievedStep(
            id=1,
            process_id=4,
            order_number=1,
            title="Шаг 1",
            short_description="кратко",
            content="Полный текст шага один.",
            previous_step_id=None,
            next_step_id=None,
            similarity=0.9,
        )
    ]
    execution.chunks = [
        RetrievedChunk(
            id=7, step_id=1, process_id=4, order_number=1,
            content="Полный текст шага один.", similarity=0.8,
        ),
        RetrievedChunk(
            id=8, step_id=2, process_id=4, order_number=2,
            content="Фрагмент шага, которого нет в steps.", similarity=0.7,
        ),
    ]
    materials = format_retrieved_materials(execution)
    assert materials.count("Полный текст шага один.") == 1, materials
    assert "Фрагмент шага, которого нет в steps." in materials, materials


@test
def test_materials_keep_chunks_when_step_has_no_content() -> None:
    execution = ExecutionResult(depth="detail", process_id=4, status="success")
    execution.steps = [
        RetrievedStep(
            id=1, process_id=4, order_number=1, title="Шаг 1", short_description="кратко",
            content=None, previous_step_id=None, next_step_id=None, similarity=0.9,
        )
    ]
    execution.chunks = [
        RetrievedChunk(
            id=7, step_id=1, process_id=4, order_number=1,
            content="Фрагмент текста шага.", similarity=0.8,
        )
    ]
    materials = format_retrieved_materials(execution)
    assert "Фрагмент текста шага." in materials, materials


# ---------- 22. общий лимит времени на сообщение ----------


class SlowLLM:
    def __init__(self, delay: float = 1.0) -> None:
        self._delay = delay

    async def complete(self, system: str, user: str) -> str:
        await asyncio.sleep(self._delay)
        return "поздний ответ"

    async def complete_json(self, system: str, user: str) -> str:
        await asyncio.sleep(self._delay)
        return plan_json()


@test
def test_message_timeout_returns_friendly_answer() -> None:
    from agent.agent import DEFAULT_TIMEOUT_MESSAGE

    agent = DocAgent(
        settings=Settings(),
        agent_settings=AgentSettings().model_copy(update={"message_timeout_seconds": 0.05}),
        llm=SlowLLM(1.0),
        retrieval=FakeRetrieval(lambda q, d, p: make_result(depth=d, process_id=p)),
        process_catalog=lambda: list(CATALOG),
    )
    result = run(agent, "Как оформить производство без заказа?")
    assert result.status == "not_found", result.status
    assert result.message == DEFAULT_TIMEOUT_MESSAGE, result.message
    assert result.attachments == []


@test
def test_llm_settings_have_short_timeouts() -> None:
    settings = AgentSettings()
    assert settings.llm_timeout_seconds <= 30.0, settings.llm_timeout_seconds
    assert settings.llm_max_retries <= 1, settings.llm_max_retries
    assert settings.message_timeout_seconds > 0


@test
def test_timeouts_are_separate_env_vars() -> None:
    """Агент и backend читают разные переменные: бюджет агента и ожидание backend'а."""
    import os

    from backend.app.config import BackendSettings

    saved = {k: os.environ.get(k) for k in ("AGENT_MESSAGE_TIMEOUT_SECONDS", "AGENT_TIMEOUT_SECONDS")}
    os.environ["AGENT_MESSAGE_TIMEOUT_SECONDS"] = "45"
    os.environ["AGENT_TIMEOUT_SECONDS"] = "90"
    try:
        assert AgentSettings().message_timeout_seconds == 45.0
        assert BackendSettings(telegram_bot_token="1:t").agent_timeout_seconds == 90.0
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value



# ---------- трассировка Opik ----------


class _FakeOpikSpan:
    """Узел дерева трассы-заглушки Opik."""

    def __init__(
        self,
        name: str,
        *,
        type: str = "general",
        input=None,
        output=None,
        metadata=None,
        model=None,
        provider=None,
        flush: bool = False,
    ) -> None:
        self.name = name
        self.type = type
        self.input = input
        self.output = output
        self.metadata = dict(metadata or {})
        self.model = model
        self.provider = provider
        self.flush = flush
        self.usage = None
        self.children: list[_FakeOpikSpan] = []

    def update(self, **patch) -> None:
        for key, value in patch.items():
            if key == "metadata" and value:
                self.metadata.update(value)
            else:
                setattr(self, key, value)


class _FakeOpik:
    """Мини-заглушка библиотеки opik: держит дерево трасс и спанов в памяти."""

    def __init__(self) -> None:
        import contextvars
        import types as _types

        self.traces: list[_FakeOpikSpan] = []
        self._stack: contextvars.ContextVar = contextvars.ContextVar("fake_opik_stack", default=())
        self.opik_context = _types.SimpleNamespace(get_current_span_data=self._current)

    def _current(self):
        stack = self._stack.get()
        return stack[-1] if stack else None

    def set_tracing_active(self, active: bool = True) -> None:
        pass

    def flush_tracker(self, timeout=None) -> None:
        pass

    def _open(self, data: _FakeOpikSpan):
        stack = self._stack.get()
        if stack:
            stack[-1].children.append(data)
        else:
            self.traces.append(data)
        return self._stack.set(stack + (data,))

    @contextmanager
    def start_as_current_trace(self, name, **kwargs):
        data = _FakeOpikSpan(
            name,
            input=kwargs.get("input"),
            output=kwargs.get("output"),
            metadata=kwargs.get("metadata"),
            flush=bool(kwargs.get("flush", False)),
        )
        token = self._open(data)
        try:
            yield data
        finally:
            self._stack.reset(token)

    @contextmanager
    def start_as_current_span(self, name, **kwargs):
        data = _FakeOpikSpan(
            name,
            type=kwargs.get("type", "general"),
            input=kwargs.get("input"),
            output=kwargs.get("output"),
            metadata=kwargs.get("metadata"),
            model=kwargs.get("model"),
            provider=kwargs.get("provider"),
        )
        token = self._open(data)
        try:
            yield data
        finally:
            self._stack.reset(token)


@contextmanager
def _fake_opik_enabled():
    """Включить трассировку с заглушкой opik (без сети); отдаёт заглушку наружу."""
    import types as _types

    from agent import tracing

    fake = _FakeOpik()
    module = _types.ModuleType("opik")
    module.start_as_current_trace = fake.start_as_current_trace
    module.start_as_current_span = fake.start_as_current_span
    module.set_tracing_active = fake.set_tracing_active
    module.flush_tracker = fake.flush_tracker
    module.opik_context = fake.opik_context

    saved_module = sys.modules.get("opik")
    saved_configure = tracing.configure_tracing
    saved_state = (tracing._configured, tracing._enabled, tracing._project_name)
    sys.modules["opik"] = module
    # DocAgent.__init__ зовёт configure_tracing — подменяем, чтобы не трогать окружение
    tracing.configure_tracing = lambda settings, force=False: True
    tracing._configured, tracing._enabled, tracing._project_name = True, True, "test-project"
    try:
        yield fake
    finally:
        tracing.configure_tracing = saved_configure
        tracing._configured, tracing._enabled, tracing._project_name = saved_state
        if saved_module is None:
            sys.modules.pop("opik", None)
        else:
            sys.modules["opik"] = saved_module


@test
def test_opik_trace_covers_all_agent_nodes() -> None:
    with _fake_opik_enabled() as fake:
        llm = FakeLLM([plan_json()], answers=[answer_json("Ответ по шагам.")])
        retrieval = FakeRetrieval(
            lambda q, d, p: make_result(depth=d, process_id=p, processes=[sample_process()])
        )
        agent = make_agent(llm, retrieval)
        result = run(
            agent,
            "Как добавить продукцию?",
            history=[{"role": "user", "content": "Как оформить производство без заказа?"}],
        )
        assert result.status == "success", result.status

    assert len(fake.traces) == 1
    trace = fake.traces[0]
    assert trace.name == "process_message"
    assert trace.flush is True
    assert trace.input["message"] == "Как добавить продукцию?"
    assert trace.input["history"] == [
        {"role": "user", "content": "Как оформить производство без заказа?"}
    ]
    assert trace.output["status"] == "success"
    assert trace.output["message"] == "Ответ по шагам."
    assert [child.name for child in trace.children] == ["analyzer", "executor", "response_generator"]

    analyzer, executor, responder = trace.children
    assert analyzer.input["message"] == "Как добавить продукцию?"
    assert analyzer.input["catalog_size"] == len(CATALOG)
    assert analyzer.output["plan"]["depth"] == "step"
    assert analyzer.output["plan"]["queries"] == ["как добавить продукцию в производство без заказа"]

    assert executor.input["queries"] == ["как добавить продукцию в производство без заказа"]
    assert executor.output["status"] == "success"
    assert [child.name for child in executor.children] == [
        "retrieval: как добавить продукцию в производство без заказа"
    ]
    retrieval_span = executor.children[0]
    assert retrieval_span.type == "tool"
    assert retrieval_span.output["status"] == "success"

    assert responder.input["depth"] == "step"
    assert responder.output == {"found": True, "answer": "Ответ по шагам."}


@test
def test_opik_llm_span_captures_prompts_and_tokens() -> None:
    from types import SimpleNamespace

    from agent import tracing
    from agent.llm import DeepSeekLLM

    class _FakeChat:
        def bind(self, **kwargs):
            return self

        async def ainvoke(self, messages):
            return SimpleNamespace(
                content='{"found": true, "answer": "ok"}',
                usage_metadata={"input_tokens": 120, "output_tokens": 15, "total_tokens": 135},
            )

    with _fake_opik_enabled() as fake:
        llm = DeepSeekLLM(AgentSettings())
        llm._client = _FakeChat()  # type: ignore[assignment]

        async def _call() -> str:
            return await llm.complete_json("системный промпт", "вопрос пользователя")

        with tracing.span("analyzer", input={"message": "x"}) as node:
            text = asyncio.run(_call())
            node.update(output={"raw": text})

    assert len(fake.traces) == 1  # спаны без открытой трассы становятся верхним узлом
    analyzer_span = fake.traces[0]
    assert analyzer_span.name == "analyzer"
    llm_span = analyzer_span.children[0]
    assert llm_span.name == "analyzer.llm"
    assert llm_span.type == "llm"
    assert llm_span.model == "deepseek-chat"
    assert llm_span.input == {
        "system": "системный промпт",
        "user": "вопрос пользователя",
        "json_mode": True,
    }
    assert llm_span.output == {"response": '{"found": true, "answer": "ok"}'}
    assert llm_span.usage == {"input_tokens": 120, "output_tokens": 15, "total_tokens": 135}


@test
def test_tracing_is_noop_when_disabled() -> None:
    from agent import tracing

    tracing.reset_tracing()
    assert tracing.configure_tracing(AgentSettings(opik_enabled=False)) is False
    tracing.reset_tracing()
    assert tracing.configure_tracing(AgentSettings(opik_enabled=True, opik_api_key=None)) is False
    tracing.reset_tracing()
    assert tracing.is_enabled() is False
    with tracing.span("noop", input={"a": 1}) as node:
        assert node.is_active is False
        node.update(output={"b": 2}, usage={"input_tokens": 1})
    with tracing.trace("noop-trace") as node:
        assert node.is_active is False
        node.update(output={"c": 3})
    assert tracing.current_span_name() is None
    tracing.flush_tracing()  # при выключенной трассировке ничего не делает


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
