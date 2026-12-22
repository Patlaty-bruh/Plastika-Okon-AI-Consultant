"""Запись запроса (request_id) и этапы его обработки для админ-панели.

`request_id` создаётся в момент получения сообщения Telegram и проходит через всю цепочку:
Telegram update → Backend → Queue → RAG Agent → Database → LLM → отправка ответа.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

STAGE_TITLES: dict[str, str] = {
    "telegram_update": "Telegram update",
    "backend": "Backend",
    "queue": "Queue",
    "rag_agent": "RAG Agent",
    "database": "Database",
    "llm": "LLM",
    "telegram_send": "Telegram",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def make_stage(
    key: str,
    subtitle: str,
    duration_sec: float | None,
    *,
    status: str = "success",
    error: str | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "key": key,
        "title": STAGE_TITLES.get(key, key),
        "subtitle": subtitle,
        "duration_sec": None if duration_sec is None else round(max(0.0, duration_sec), 4),
        "status": status,
        "error": error,
        "started_at": started_at.isoformat() if started_at else None,
        "finished_at": finished_at.isoformat() if finished_at else None,
    }


@dataclass
class RequestRecord:
    """Состояние обработки одного запроса; в `request_log` пишется в конце обработки."""

    request_id: str
    chat_id: int
    user_id: int | None
    user_name: str
    username: str
    message: str
    received_at: datetime
    queued_at: datetime | None = None
    stages: list[dict[str, Any]] = field(default_factory=list)
    status: str = "error"
    agent_status: str | None = None
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_sec: float | None = None
    queue_wait_sec: float | None = None
    agent_sec: float | None = None
    send_sec: float | None = None
    db_sec: float | None = None
    llm_sec: float | None = None
    llm_calls: int | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    opik_trace_id: str | None = None
    attachments_count: int = 0
    routing: dict[str, Any] | None = None

    def to_row(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "chat_id": self.chat_id,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "username": self.username,
            "message": self.message,
            "status": self.status,
            "agent_status": self.agent_status,
            "error": self.error,
            "received_at": self.received_at,
            "queued_at": self.queued_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_sec": self.duration_sec,
            "queue_wait_sec": self.queue_wait_sec,
            "agent_sec": self.agent_sec,
            "send_sec": self.send_sec,
            "db_sec": self.db_sec,
            "llm_sec": self.llm_sec,
            "llm_calls": self.llm_calls,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "opik_trace_id": self.opik_trace_id,
            "attachments_count": self.attachments_count,
            "routing": self.routing,
            "stages": self.stages,
        }
