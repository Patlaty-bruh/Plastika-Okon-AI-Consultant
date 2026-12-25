"""Pydantic-схемы ядра агента: сообщения, состояние, план поиска, блоки ответа, результат."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, model_validator

Depth = Literal["overview", "step", "detail"]
AgentStatus = Literal["success", "clarification", "not_found"]


class Message(BaseModel):
    """Сообщение истории диалога (передаётся backend'ом снаружи)."""

    role: Literal["user", "assistant", "system"] = "user"
    content: str

    @classmethod
    def from_raw(cls, raw: "Message | dict[str, Any]") -> "Message":
        if isinstance(raw, Message):
            return raw
        if isinstance(raw, dict):
            return cls.model_validate(raw)
        raise TypeError(f"Сообщение истории должно быть Message или dict, получено {type(raw).__name__}")


class CurrentTopic(BaseModel):
    """Актуальная тема разговора."""

    title: str = Field(min_length=1)
    process_id: int | None = None


class AgentState(BaseModel):
    """Состояние диалога. Хранится только актуальная тема."""

    current_topic: CurrentTopic | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()


class ProcessRef(BaseModel):
    """Процесс из каталога документации (используется для выбора process_id)."""

    id: int
    title: str


class TopicOption(BaseModel):
    """Вариант уточнения.

    process_id заполнен для темы-процесса из каталога (LLM №1);
    process_id=None — текстовый вариант продолжения (кнопка-ответ на вопрос LLM №2).
    """

    process_id: int | None = None
    title: str
    # Для кнопки-шага (process_id=None): к какому процессу и шагу относится вариант
    step_process_id: int | None = None
    step_order: int | None = None


class SelectedTopic(BaseModel):
    """Тема, выбранная пользователем кнопкой из предложенных вариантов."""

    process_id: int
    title: str


class StepOption(BaseModel):
    """Шаг процесса для кнопки перехода между шагами."""

    process_id: int
    order_number: int | None = None
    title: str


class SelectedStep(BaseModel):
    """Шаг, выбранный пользователем кнопкой (передаётся агенту явно, а не из истории)."""

    process_id: int
    order_number: int | None = None
    title: str


class ClarificationContext(BaseModel):
    """Контекст незавершённого уточнения (пользователь ответил текстом на уточняющий вопрос)."""

    original_message: str
    clarification_message: str | None = None
    topic_options: list[TopicOption] = Field(default_factory=list)


class SearchPlan(BaseModel):
    """План поиска (результат первого вызова LLM)."""

    depth: Depth = "step"
    process_id: int | None = None
    queries: list[str] = Field(default_factory=list)
    # прикладывать ли к ответу исходный документ процесса (только вопрос о процессе в целом)
    attach_document: bool = False

    @model_validator(mode="after")
    def _normalize(self) -> "SearchPlan":
        if self.process_id is not None:
            if isinstance(self.process_id, bool) or self.process_id <= 0:
                raise ValueError("process_id должен быть положительным целым числом или null")
        self.queries = [q.strip() for q in self.queries if q and q.strip()]
        return self


class AnalysisResponse(BaseModel):
    """Ответ первого LLM-вызова: как обработать запрос."""

    status: Literal["answer", "clarification", "no_rag"] = "answer"
    clarification_message: str | None = None
    topic_options: list[TopicOption] = Field(default_factory=list)
    search_plan: SearchPlan | None = None
    answer: str | None = None

    @model_validator(mode="after")
    def _normalize(self) -> "AnalysisResponse":
        if self.status == "clarification":
            self.clarification_message = (self.clarification_message or "").strip()
            self.search_plan = None
            self.answer = None
        elif self.status == "no_rag":
            self.clarification_message = None
            self.topic_options = []
            self.search_plan = None
            self.answer = (self.answer or "").strip() or None
        else:
            self.clarification_message = None
            self.topic_options = []
            self.answer = None
        if self.topic_options:
            self.topic_options = self.topic_options[:10]
        return self


class TextBlock(BaseModel):
    """Текстовый блок ответа."""

    type: Literal["text"] = "text"
    content: str


class ImageBlock(BaseModel):
    """Блок изображения ответа (ссылка на изображение из результатов RAG-поиска)."""

    type: Literal["image"] = "image"
    image_id: int


ContentBlock = Annotated[TextBlock | ImageBlock, Field(discriminator="type")]


class AgentResponse(BaseModel):
    """Ответ второго LLM-вызова: упорядоченный список текстовых и графических блоков."""

    status: Literal["success", "not_found", "clarification"] = "success"
    content: list[ContentBlock] = Field(default_factory=list)
    # варианты-кнопки для status="clarification" (короткие ответы пользователя)
    options: list[str] = Field(default_factory=list)


class ImageAsset(BaseModel):
    """Метаданные изображения из ответа агента (для отправки backend'ом по image_id)."""

    image_id: int
    path: str
    description: str | None = None


class Attachment(BaseModel):
    """Файл-вложение к ответу агента (исходный документ процесса)."""

    type: Literal["image", "file"]
    path: str
    description: str | None = None


class FaqButton(BaseModel):
    """Кнопка готового ответа FAQ: открыть FAQ-запись или перелистнуть страницу шагов."""

    label: str
    faq_id: int | None = None
    step_id: int | None = None
    process_id: int | None = None
    page: int | None = None
    exclude_step_id: int | None = None


class FaqPage(BaseModel):
    """Страница кнопок шагов процесса для готового ответа FAQ."""

    process_id: int
    page: int = 0
    pages: int = 0
    buttons: list[FaqButton] = Field(default_factory=list)
    exclude_step_id: int | None = None


class RoutingInfo(BaseModel):
    """Метаданные маршрутизации сообщения (до вызова основного Agent)."""

    request_id: str
    reason: Literal["invalid", "direct_response", "direct_agent", "faq", "agent_fallback"]
    validation_result: str = ""
    faq_id: int | None = None
    similarity: float | None = None
    agent_called: bool = False
    timings: dict[str, float] = Field(default_factory=dict)
    error: str | None = None


class AgentMetrics(BaseModel):
    """Метрики обработки сообщения: LLM, поиск по БД, токены, ссылка на трассу Opik."""

    model: str | None = None
    llm_calls: int = 0
    llm_sec: float = 0.0
    database_sec: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    chunks_found: int | None = None
    steps_found: int | None = None
    processes_found: int | None = None
    opik_trace_id: str | None = None
    timed_out: bool = False


class AgentResult(BaseModel):
    """Результат обработки сообщения пользователя."""

    status: AgentStatus
    # текстовый ответ для clarification / not_found (и сводка текстовых блоков для success)
    message: str = ""
    content: list[ContentBlock] = Field(default_factory=list)
    topic_options: list[TopicOption] = Field(default_factory=list)
    # варианты-кнопки уточняющего вопроса LLM №2 (продолжение текстом)
    follow_up_options: list[str] = Field(default_factory=list)
    # структурированные кнопки-шаги: процесс + номер шага + подпись
    follow_up_steps: list[StepOption] = Field(default_factory=list)
    # кнопки готовых ответов FAQ (процесс → шаги, шаг → соседние шаги и процесс)
    faq_buttons: list[FaqButton] = Field(default_factory=list)
    # пометка «Вы выбрали шаг …» для ответа шага FAQ (отправляется отдельным сообщением)
    faq_note: str | None = None
    images: list[ImageAsset] = Field(default_factory=list)
    # исходные документы процесса (прикладываются только к вопросу о процессе в целом)
    attachments: list[Attachment] = Field(default_factory=list)
    state: AgentState = Field(default_factory=AgentState)
    metrics: AgentMetrics | None = None
    routing: RoutingInfo | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()
