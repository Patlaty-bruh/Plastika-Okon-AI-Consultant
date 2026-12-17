"""Роутеры Backend админ-панели: авторизация и проксирование к API Backend бота."""

from __future__ import annotations

import logging
import time
from typing import Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.client import BotBackendClient, BotBackendError
from app.config import AdminSettings
from app.schemas import (
    AdminUser,
    DashboardActivity,
    DashboardCosts,
    DashboardMonitoring,
    DashboardSummary,
    ErrorsListResponse,
    HealthResponse,
    ServicesHealthResponse,
    TraceDetails,
    TraceOpikResponse,
    TracesListResponse,
    UserRequestsResponse,
    UsersListResponse,
)

log = logging.getLogger(__name__)

VERSION = "1.0.0"
PeriodQuery = Literal["today", "7d", "30d"]
StatusFilter = Literal["all", "success", "not_found", "error"]
UserStatusFilter = Literal["all", "active", "blocked"]


def _settings(request: Request) -> AdminSettings:
    return request.app.state.settings


def _client(request: Request) -> BotBackendClient:
    return request.app.state.client


def _error_response(exc: BotBackendError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code or 502, content={"detail": exc.message})


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/admin")

    async def proxy(request: Request, method: str, path: str, **kwargs: Any) -> JSONResponse:
        client = _client(request)
        try:
            payload = await client.request(method, path, **kwargs)
        except BotBackendError as exc:
            if exc.status_code and exc.status_code >= 500:
                log.error("Ошибка Backend бота на %s %s: %s", method, path, exc.message)
            return _error_response(exc)
        return JSONResponse(content=payload)

    # ---------- Обзор ----------

    @router.get("/dashboard/summary", response_model=DashboardSummary)
    async def dashboard_summary(request: Request, period: PeriodQuery = "today") -> JSONResponse:
        return await proxy(request, "GET", "/api/admin/dashboard/summary", params={"period": period})

    @router.get("/dashboard/activity", response_model=DashboardActivity)
    async def dashboard_activity(request: Request, period: PeriodQuery = "today") -> JSONResponse:
        return await proxy(request, "GET", "/api/admin/dashboard/activity", params={"period": period})

    @router.get("/dashboard/costs", response_model=DashboardCosts)
    async def dashboard_costs(request: Request) -> JSONResponse:
        return await proxy(request, "GET", "/api/admin/dashboard/costs")

    @router.get("/dashboard/monitoring", response_model=DashboardMonitoring)
    async def dashboard_monitoring(request: Request) -> JSONResponse:
        return await proxy(request, "GET", "/api/admin/dashboard/monitoring")

    # ---------- Пользователи ----------

    @router.get("/users", response_model=UsersListResponse)
    async def list_users(
        request: Request,
        search: str = "",
        status: UserStatusFilter = "all",
        page: int = 1,
        pageSize: int = 20,
    ) -> JSONResponse:
        return await proxy(
            request, "GET", "/api/admin/users",
            params={"search": search, "status": status, "page": page, "pageSize": pageSize},
        )

    @router.post("/users", response_model=None)
    async def add_user(request: Request) -> JSONResponse:
        body = await request.json()
        try:
            payload = await _client(request).request("POST", "/api/admin/users", json=body)
        except BotBackendError as exc:
            return _error_response(exc)
        return JSONResponse(status_code=201, content=payload)

    @router.patch("/users/{user_id}", response_model=AdminUser)
    async def update_user(request: Request, user_id: int) -> JSONResponse:
        body = await request.json()
        return await proxy(request, "PATCH", f"/api/admin/users/{user_id}", json=body)

    @router.get("/users/{user_id}/requests", response_model=UserRequestsResponse)
    async def user_requests(
        request: Request, user_id: int, page: int = 1, pageSize: int = 50
    ) -> JSONResponse:
        return await proxy(
            request, "GET", f"/api/admin/users/{user_id}/requests",
            params={"page": page, "pageSize": pageSize},
        )

    @router.patch("/users/{user_id}/status")
    async def update_user_status(request: Request, user_id: int) -> JSONResponse:
        body = await request.json()
        return await proxy(request, "PATCH", f"/api/admin/users/{user_id}/status", json=body)

    # ---------- Трассировка ----------

    @router.get("/traces", response_model=TracesListResponse)
    async def list_traces(
        request: Request,
        search: str = "",
        status: StatusFilter = "all",
        page: int = 1,
        pageSize: int = 50,
    ) -> JSONResponse:
        return await proxy(
            request, "GET", "/api/admin/traces",
            params={"search": search, "status": status, "page": page, "pageSize": pageSize},
        )

    @router.get("/traces/{request_id}", response_model=TraceDetails)
    async def get_trace(request: Request, request_id: str) -> JSONResponse:
        return await proxy(request, "GET", f"/api/admin/traces/{request_id}")

    @router.get("/traces/{request_id}/opik", response_model=TraceOpikResponse)
    async def get_trace_opik(request: Request, request_id: str) -> JSONResponse:
        return await proxy(request, "GET", f"/api/admin/traces/{request_id}/opik")

    # ---------- Ошибки ----------

    @router.get("/errors", response_model=ErrorsListResponse)
    async def list_errors(
        request: Request,
        component: str = "",
        dateFrom: str | None = None,
        dateTo: str | None = None,
        page: int = 1,
        pageSize: int = 50,
    ) -> JSONResponse:
        params: dict[str, Any] = {"component": component, "page": page, "pageSize": pageSize}
        if dateFrom:
            params["dateFrom"] = dateFrom
        if dateTo:
            params["dateTo"] = dateTo
        return await proxy(request, "GET", "/api/admin/errors", params=params)

    # ---------- Подключение / здоровье ----------

    @router.get("/health", response_model=HealthResponse)
    async def health(request: Request) -> JSONResponse:
        client = _client(request)
        started = time.perf_counter()
        try:
            payload = await client.request(
                "GET", "/api/admin/health", timeout=_settings(request).health_timeout_seconds
            )
        except BotBackendError as exc:
            latency = round((time.perf_counter() - started) * 1000, 1)
            return JSONResponse(
                content={
                    "status": "down",
                    "version": VERSION,
                    "checkedAt": _now_iso(),
                    "latencyMs": latency,
                    "detail": exc.message,
                }
            )
        latency = round((time.perf_counter() - started) * 1000, 1)
        status = payload.get("status") if isinstance(payload, dict) else "degraded"
        if status not in ("ok", "degraded", "down"):
            status = "degraded"
        return JSONResponse(
            content={
                "status": status,
                "version": VERSION,
                "checkedAt": payload.get("checkedAt") if isinstance(payload, dict) else _now_iso(),
                "latencyMs": latency,
            }
        )

    @router.get("/health/services", response_model=ServicesHealthResponse)
    async def services_health(request: Request) -> JSONResponse:
        return await proxy(
            request, "GET", "/api/admin/health/services",
            timeout=_settings(request).health_timeout_seconds,
        )

    return router


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def setup_logging(level: str) -> None:
    """Логирование в stderr без шумных HTTP-библиотек. Секреты не логируются."""
    import logging

    logging.basicConfig(
        level=getattr(logging, (level or "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
