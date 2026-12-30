"""Административный HTTP API Backend бота (для Backend админ-панели).

Все маршруты требуют заголовок `X-API-Key: <ADMIN_API_KEY>`.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone, tzinfo
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request

from backend.app.admin_schemas import (
    AddUserPayload,
    AdminUser,
    DashboardActivity,
    DashboardCosts,
    DashboardMonitoring,
    DashboardSummary,
    ErrorItem,
    ErrorsListResponse,
    HealthResponse,
    ServicesHealthResponse,
    TraceDetails,
    TraceOpikResponse,
    TracesListResponse,
    UpdateUserPayload,
    UpdateUserStatusPayload,
    UserRequestsResponse,
    UsersListResponse,
)
from backend.app.services.admin_service import AdminService, tz_for
from backend.app.database.admin_store import UserAlreadyExists

log = logging.getLogger(__name__)

PeriodQuery = Literal["today", "7d", "30d"]


def _service(request: Request) -> AdminService:
    return request.app.state.admin_service


def _admin_store(request: Request):
    return request.app.state.admin_store


def require_admin_key(request: Request) -> None:
    settings = request.app.state.settings
    expected = settings.admin_key
    if not expected:
        raise HTTPException(status_code=401, detail="Неверный или отсутствующий API Key")
    state = getattr(request.app.state, "admin_auth_failures", None)
    if state is None:
        state = {}
        request.app.state.admin_auth_failures = state
    client_host = request.client.host if request.client else "unknown"
    now = time.monotonic()
    window = 60.0
    max_failures = 10
    failures = [ts for ts in state.get(client_host, []) if now - ts < window]
    if len(failures) >= max_failures:
        state[client_host] = failures
        raise HTTPException(
            status_code=429,
            detail="Слишком много неудачных попыток. Повторите позже.",
            headers={"Retry-After": str(max(1, int(window - (now - failures[0]))))},
        )
    provided = (request.headers.get("X-API-Key") or "").encode("utf-8")
    if not provided or not secrets.compare_digest(provided, expected.encode("utf-8")):
        failures.append(now)
        state[client_host] = failures
        raise HTTPException(status_code=401, detail="Неверный или отсутствующий API Key")
    state.pop(client_host, None)


def _user_out(user: dict[str, Any]) -> AdminUser:
    telegram_id = str(user["telegram_id"])
    return AdminUser(
        id=telegram_id,
        telegram_id=telegram_id,
        name=user.get("name") or "",
        username=user.get("username") or "",
        status=user.get("status") or "active",
        requests_count=int(user.get("requests_count") or 0),
        added_at=user.get("added_at") or "",
        last_activity_at=user.get("last_activity_at"),
    )


TelegramIdPath = Annotated[int, Path(ge=1, le=9223372036854775807)]


def _parse_date(
    value: str | None,
    *,
    tz: tzinfo | None = None,
    end_of_day: bool = False,
) -> datetime | None:
    """Разобрать дату фильтра в часовом поясе админки (date-to — следующий день, не включая)."""
    if not value:
        return None
    zone = tz or timezone.utc
    text = value.strip()
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            day = date.fromisoformat(text)
            result = datetime.combine(day, dt_time.min, tzinfo=zone)
            if end_of_day:
                result += timedelta(days=1)
            return result
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Некорректная дата: {value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed


def build_admin_router() -> APIRouter:
    router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin_key)])

    # ---------- Обзор ----------

    @router.get("/dashboard/summary", response_model=DashboardSummary)
    async def dashboard_summary(request: Request, period: PeriodQuery = "today") -> DashboardSummary:
        data = await _service(request).dashboard_summary(period)
        return DashboardSummary.model_validate(data)

    @router.get("/dashboard/activity", response_model=DashboardActivity)
    async def dashboard_activity(request: Request, period: PeriodQuery = "today") -> DashboardActivity:
        data = await _service(request).dashboard_activity(period)
        return DashboardActivity.model_validate(data)

    @router.get("/dashboard/costs", response_model=DashboardCosts)
    async def dashboard_costs(request: Request) -> DashboardCosts:
        data = await _service(request).dashboard_costs()
        return DashboardCosts.model_validate(data)

    @router.get("/dashboard/monitoring", response_model=DashboardMonitoring)
    async def dashboard_monitoring(request: Request) -> DashboardMonitoring:
        data = await _service(request).dashboard_monitoring()
        return DashboardMonitoring.model_validate(data)

    # ---------- Пользователи ----------

    @router.get("/users", response_model=UsersListResponse)
    async def list_users(
        request: Request,
        search: str = "",
        status: Literal["active", "blocked", "all"] = "all",
        page: int = Query(1, ge=1),
        pageSize: int = Query(20, ge=1, le=500),
    ) -> UsersListResponse:
        status_filter = "" if status == "all" else status
        items, total = await asyncio.to_thread(
            _admin_store(request).list_users,
            search=search, status=status_filter, page=page, page_size=pageSize,
        )
        return UsersListResponse(
            items=[_user_out(item) for item in items], total=total, page=page, page_size=pageSize
        )

    @router.post("/users", response_model=AdminUser, status_code=201)
    async def add_user(request: Request, payload: AddUserPayload) -> AdminUser:
        try:
            user = await asyncio.to_thread(
                _admin_store(request).add_user,
                int(payload.telegram_id),
                (payload.name or "").strip(),
                (payload.username or "").strip().lstrip("@"),
            )
        except UserAlreadyExists as exc:
            raise HTTPException(
                status_code=409, detail="Пользователь с таким Telegram ID уже существует."
            ) from exc
        return _user_out(user)

    @router.get("/users/{user_id}", response_model=AdminUser)
    async def get_user(request: Request, user_id: TelegramIdPath) -> AdminUser:
        user = await asyncio.to_thread(_admin_store(request).get_user, user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        return _user_out(user)

    @router.patch("/users/{user_id}", response_model=AdminUser)
    async def update_user(request: Request, user_id: TelegramIdPath, payload: UpdateUserPayload) -> AdminUser:
        user = await asyncio.to_thread(
            _admin_store(request).update_user,
            user_id,
            (payload.name or "").strip(),
            (payload.username or "").strip().lstrip("@"),
        )
        if user is None:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        return _user_out(user)

    @router.patch("/users/{user_id}/status", response_model=AdminUser)
    async def update_user_status(
        request: Request, user_id: TelegramIdPath, payload: UpdateUserStatusPayload
    ) -> AdminUser:
        user = await asyncio.to_thread(_admin_store(request).set_user_status, user_id, payload.status)
        if user is None:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        return _user_out(user)

    @router.get("/users/{user_id}/requests", response_model=UserRequestsResponse)
    async def user_requests(
        request: Request,
        user_id: TelegramIdPath,
        page: int = Query(1, ge=1),
        pageSize: int = Query(50, ge=1, le=500),
    ) -> UserRequestsResponse:
        rows, total = await asyncio.to_thread(
            _admin_store(request).user_requests, user_id, page=page, page_size=pageSize
        )
        items = [
            {
                "request_id": row["request_id"],
                "message": row["message"],
                "status": row["status"],
                "created_at": row.get("received_at") or "",
                "duration_sec": round(float(row.get("duration_sec") or 0.0), 2),
            }
            for row in rows
        ]
        return UserRequestsResponse.model_validate({"items": items, "total": total})

    # ---------- Трассировка ----------

    @router.get("/traces", response_model=TracesListResponse)
    async def list_traces(
        request: Request,
        search: str = "",
        status: Literal["success", "not_found", "error", "all"] = "all",
        page: int = Query(1, ge=1),
        pageSize: int = Query(50, ge=1, le=500),
    ) -> TracesListResponse:
        status_filter = "" if status == "all" else status
        rows, total = await asyncio.to_thread(
            _admin_store(request).list_requests,
            search=search, status=status_filter, page=page, page_size=pageSize,
        )
        service = _service(request)
        items = [service.to_trace_summary(row) for row in rows]
        return TracesListResponse.model_validate(
            {"items": items, "total": total, "page": page, "page_size": pageSize}
        )

    @router.get("/traces/{request_id}", response_model=TraceDetails)
    async def get_trace(request: Request, request_id: str) -> TraceDetails:
        row = await asyncio.to_thread(_admin_store(request).get_request, request_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Запрос не найден")
        return TraceDetails.model_validate(_service(request).to_trace_details(row))

    @router.get("/traces/{request_id}/opik", response_model=TraceOpikResponse)
    async def get_trace_opik(request: Request, request_id: str) -> TraceOpikResponse:
        row = await asyncio.to_thread(_admin_store(request).get_request, request_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Запрос не найден")
        link = _service(request).opik_link(row)
        if not link["trace_id"]:
            raise HTTPException(status_code=404, detail="Трассировка Opik для этого запроса не найдена")
        return TraceOpikResponse.model_validate(link)

    # ---------- Ошибки ----------

    @router.get("/errors", response_model=ErrorsListResponse)
    async def list_errors(
        request: Request,
        component: str = "",
        dateFrom: str | None = None,
        dateTo: str | None = None,
        page: int = Query(1, ge=1),
        pageSize: int = Query(50, ge=1, le=500),
    ) -> ErrorsListResponse:
        items, total = await asyncio.to_thread(
            _admin_store(request).list_errors,
            component=component,
            date_from=_parse_date(
                dateFrom, tz=tz_for(request.app.state.settings)
            ),
            date_to=_parse_date(
                dateTo, tz=tz_for(request.app.state.settings), end_of_day=True
            ),
            page=page,
            page_size=pageSize,
        )
        return ErrorsListResponse.model_validate(
            {
                "items": [ErrorItem.model_validate(item) for item in items],
                "total": total,
                "page": page,
                "page_size": pageSize,
            }
        )

    # ---------- Подключение / здоровье ----------

    @router.get("/health", response_model=HealthResponse)
    async def health(request: Request) -> HealthResponse:
        data = await _service(request).health()
        return HealthResponse.model_validate(data)

    @router.get("/health/services", response_model=ServicesHealthResponse)
    async def services_health(request: Request) -> ServicesHealthResponse:
        services = await _service(request).collect_services()
        return ServicesHealthResponse.model_validate(
            {"services": services, "checked_at": datetime.now().astimezone().isoformat()}
        )

    return router
