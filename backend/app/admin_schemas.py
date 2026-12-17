"""Pydantic-схемы административного API Backend бота (совместимы с типами Frontend)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel

DashboardPeriod = Literal["today", "7d", "30d"]
RequestStatus = Literal["success", "not_found", "error"]
UserStatus = Literal["active", "blocked"]


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


# ---------- Обзор ----------

class SummaryChanges(CamelModel):
    total_requests: str
    avg_response_time: str


class DashboardSummary(CamelModel):
    period: DashboardPeriod
    total_requests: int
    unique_users: int
    avg_response_time_sec: float
    not_found_percent: float
    not_found_count: int
    success_requests: int
    technical_errors: int
    changes: SummaryChanges


class ActivityPoint(CamelModel):
    label: str
    value: int


class DashboardActivity(CamelModel):
    period: DashboardPeriod
    total: int
    points: list[ActivityPoint]


class DashboardCosts(CamelModel):
    period_label: str
    total_cost_usd: float | None
    input_tokens: int
    output_tokens: int
    avg_cost_per_request_usd: float | None


class ServiceStatus(CamelModel):
    key: Literal["backend", "rag_agent", "database", "opik"]
    name: str
    status: Literal["online", "offline", "degraded"]
    latency_ms: float | None = None


class ResourceUsage(CamelModel):
    percent: float
    used: float
    total: float
    unit: str


class QueueStats(CamelModel):
    size: int
    active_tasks: int
    avg_wait_sec: float


class ActiveUser(CamelModel):
    id: str
    name: str
    username: str
    requests: int


class DashboardMonitoring(CamelModel):
    cpu: ResourceUsage | None
    ram: ResourceUsage | None
    services: list[ServiceStatus]
    queue: QueueStats
    top_users: list[ActiveUser]


# ---------- Пользователи ----------

class AdminUser(CamelModel):
    id: str
    telegram_id: str
    name: str
    username: str
    status: UserStatus
    requests_count: int
    added_at: str
    last_activity_at: str | None


class UsersListResponse(CamelModel):
    items: list[AdminUser]
    total: int
    page: int
    page_size: int


class AddUserPayload(CamelModel):
    telegram_id: str
    name: str | None = ""
    username: str | None = ""

    @field_validator("telegram_id")
    @classmethod
    def _validate_telegram_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.isdigit() or not 5 <= len(cleaned) <= 15:
            raise ValueError("Telegram ID должен состоять из 5–15 цифр")
        return cleaned


class UpdateUserPayload(CamelModel):
    """Редактирование профиля пользователя (пустые поля очищают значение)."""

    name: str | None = ""
    username: str | None = ""

    @field_validator("name", "username")
    @classmethod
    def _strip_and_limit(cls, value: str | None) -> str:
        cleaned = (value or "").strip()
        if len(cleaned) > 128:
            raise ValueError("Поле не должно превышать 128 символов")
        return cleaned


class UpdateUserStatusPayload(CamelModel):
    status: UserStatus


class UserRequestItem(CamelModel):
    request_id: str
    message: str
    status: RequestStatus
    created_at: str
    duration_sec: float


class UserRequestsResponse(CamelModel):
    items: list[UserRequestItem]
    total: int


# ---------- Трассировка ----------

class TraceSummary(CamelModel):
    request_id: str
    message: str
    status: RequestStatus
    created_at: str
    duration_sec: float
    user_name: str | None = None


class TracesListResponse(CamelModel):
    items: list[TraceSummary]
    total: int
    page: int
    page_size: int


class TraceStep(CamelModel):
    key: str
    title: str
    subtitle: str
    duration_sec: float | None
    status: Literal["success", "error", "skipped"]
    error: str | None = None


class TraceDetails(TraceSummary):
    user_id: str | None = None
    username: str | None = None
    steps: list[TraceStep]
    opik_trace_id: str
    opik_url: str
    tokens_in: int
    tokens_out: int


class TraceOpikResponse(CamelModel):
    request_id: str
    trace_id: str
    url: str


# ---------- Ошибки ----------

class ErrorItem(CamelModel):
    request_id: str
    component: str
    title: str
    message: str
    created_at: str
    stage_title: str = ""


class ErrorsListResponse(CamelModel):
    items: list[ErrorItem]
    total: int
    page: int
    page_size: int


# ---------- Подключение / здоровье ----------

class HealthResponse(CamelModel):
    status: Literal["ok", "degraded", "down"]
    version: str | None = None
    checked_at: str
    latency_ms: float


class ServicesHealthResponse(CamelModel):
    services: list[ServiceStatus]
    checked_at: str


def as_dict(model: BaseModel) -> dict[str, Any]:
    """Сериализация с camelCase-алиасами (как отдаёт FastAPI)."""
    return model.model_dump(by_alias=True)
