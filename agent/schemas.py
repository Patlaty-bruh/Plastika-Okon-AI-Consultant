"""Pydantic-схемы ядра агента: сообщения, состояние, план поиска, результат."""

from __future__ import annotations

from typing import Any, Literal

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


class SearchPlan(BaseModel):
    """Результат первого вызова LLM: что и как искать."""

    needs_rag: bool = False
    needs_clarification: bool = False
    clarification_question: str | None = None
    reset_topic: bool = False
    current_topic: CurrentTopic | None = None
    depth: Depth = "step"
    # прикладывать ли к ответу исходный документ процесса (только вопрос о процессе в целом)
    attach_document: bool = False
    process_id: int | None = None
    queries: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _normalize(self) -> "SearchPlan":
        if self.reset_topic:
            self.current_topic = None
            self.process_id = None
        if self.process_id is not None:
            if isinstance(self.process_id, bool) or self.process_id <= 0:
                raise ValueError("process_id должен быть положительным целым числом или null")
        if self.current_topic is not None:
            self.current_topic.title = self.current_topic.title.strip()
            if not self.current_topic.title:
                raise ValueError("current_topic.title не может быть пустым")
            if self.process_id is None and self.current_topic.process_id is not None:
                self.process_id = self.current_topic.process_id
        if self.needs_clarification:
            question = (self.clarification_question or "").strip()
            if not question:
                raise ValueError("При needs_clarification=true обязателен clarification_question")
            self.clarification_question = question
            self.needs_rag = False
            self.queries = []
            self.attach_document = False
            return self
        self.clarification_question = None
        if not self.needs_rag:
            self.queries = []
            self.attach_document = False
            return self
        cleaned = [q.strip() for q in self.queries if q and q.strip()]
        if not cleaned:
            raise ValueError("При needs_rag=true нужен хотя бы один непустой поисковый запрос")
        self.queries = cleaned
        return self


class Attachment(BaseModel):
    """Вложение к ответу агента: изображение или исходный документ."""

    type: Literal["image", "file"]
    path: str
    description: str | None = None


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
    message: str
    attachments: list[Attachment] = Field(default_factory=list)
    state: AgentState = Field(default_factory=AgentState)
    metrics: AgentMetrics | None = None

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()
