"""Сервис административного API: агрегация статистики, трассировок и ошибок для админ-панели.

Читает журнал запросов и пользователей из PostgreSQL (`request_log`, `telegram_users`),
фактическое состояние очереди у `MessageWorker`, здоровье агента/БД/Opik.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import psycopg

from backend.app.config import BackendSettings
from backend.app.database.admin_store import AdminStore
from backend.app.services.agent_client import AgentClient

log = logging.getLogger(__name__)

STAGE_ORDER = (
    "telegram_update",
    "backend",
    "queue",
    "rag_agent",
    "database",
    "llm",
    "telegram_send",
)
STAGE_DEFAULTS = {
    "telegram_update": ("Telegram update", "Сообщение получено"),
    "backend": ("Backend", "Проверка доступа · request_id создан"),
    "queue": ("Queue", "Задача добавлена и извлечена"),
    "rag_agent": ("RAG Agent", "Агент не вызывался"),
    "database": ("Database", "Поиск по документации не выполнялся"),
    "llm": ("LLM", "LLM не вызывалась"),
    "telegram_send": ("Telegram", "Ответ не отправлялся"),
}
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def tz_for(settings: BackendSettings) -> tzinfo:
    try:
        return ZoneInfo(settings.admin_timezone)
    except Exception:  # noqa: BLE001 — нет базы часовых поясов → UTC
        return timezone.utc


def period_range(period: str, tz: tzinfo) -> tuple[datetime, datetime, datetime]:
    """Начало/конец периода и начало предыдущего периода (для изменений)."""
    now = datetime.now(tz)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "today":
        start = midnight
        end = start + timedelta(days=1)
        return start, end, start - timedelta(days=1)
    if period == "7d":
        start = midnight - timedelta(days=6)
        end = start + timedelta(days=7)
        return start, end, start - timedelta(days=7)
    start = midnight - timedelta(days=29)
    end = start + timedelta(days=30)
    return start, end, start - timedelta(days=30)


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    users = {row["user_id"] for row in rows if row.get("user_id") is not None}
    durations = [float(row["duration_sec"]) for row in rows if row.get("duration_sec") is not None]
    not_found = sum(1 for row in rows if row.get("status") == "not_found")
    success = sum(1 for row in rows if row.get("status") == "success")
    errors = sum(1 for row in rows if row.get("status") == "error")
    return {
        "total": total,
        "unique_users": len(users),
        "avg_duration": round(sum(durations) / len(durations), 2) if durations else 0.0,
        "not_found": not_found,
        "not_found_percent": round(not_found / total * 100, 1) if total else 0.0,
        "success": success,
        "errors": errors,
    }


def _percent_change(current: int, previous: int) -> str:
    if previous <= 0:
        return "Нет данных для сравнения"
    change = (current - previous) / previous * 100
    return f"{change:+.1f}% к прошлому периоду".replace(".", ",")


def _seconds_change(current: float, previous: float, previous_total: int) -> str:
    if previous_total <= 0:
        return "Нет данных для сравнения"
    change = current - previous
    return f"{change:+.1f} сек к прошлому периоду".replace(".", ",")


class AdminService:
    def __init__(
        self,
        settings: BackendSettings,
        *,
        admin_store: AdminStore,
        worker: Any | None = None,
        agent_client: AgentClient | None = None,
    ) -> None:
        self._settings = settings
        self._store = admin_store
        self._worker = worker
        self._agent = agent_client

    @property
    def settings(self) -> BackendSettings:
        return self._settings

    # ---------- Обзор ----------

    async def dashboard_summary(self, period: str) -> dict[str, Any]:
        start, end, prev_start = period_range(period, tz_for(self._settings))
        current_rows, _ = await asyncio.to_thread(
            self._store.list_all_requests, date_from=start, date_to=end
        )
        previous_rows, _ = await asyncio.to_thread(
            self._store.list_all_requests, date_from=prev_start, date_to=start
        )
        current = _aggregate(current_rows)
        previous = _aggregate(previous_rows)
        return {
            "period": period,
            "total_requests": current["total"],
            "unique_users": current["unique_users"],
            "avg_response_time_sec": current["avg_duration"],
            "not_found_percent": current["not_found_percent"],
            "not_found_count": current["not_found"],
            "success_requests": current["success"],
            "technical_errors": current["errors"],
            "changes": {
                "total_requests": _percent_change(current["total"], previous["total"]),
                "avg_response_time": _seconds_change(
                    current["avg_duration"], previous["avg_duration"], previous["total"]
                ),
            },
        }

    async def dashboard_activity(self, period: str) -> dict[str, Any]:
        tz = tz_for(self._settings)
        start, end, _ = period_range(period, tz)
        rows, _ = await asyncio.to_thread(
            self._store.list_all_requests, date_from=start, date_to=end
        )
        points: list[dict[str, Any]] = []
        if period == "today":
            buckets = [0] * 24
            for row in rows:
                moment = _parse_dt(row.get("received_at"))
                if moment is not None:
                    buckets[moment.astimezone(tz).hour] += 1
            points = [{"label": f"{hour:02d}:00", "value": value} for hour, value in enumerate(buckets)]
        elif period == "7d":
            buckets = [0] * 7
            for row in rows:
                moment = _parse_dt(row.get("received_at"))
                if moment is not None:
                    buckets[(moment.astimezone(tz).date() - start.date()).days] += 1
            points = [
                {"label": WEEKDAYS[(start.date() + timedelta(days=index)).weekday()], "value": value}
                for index, value in enumerate(buckets)
            ]
        else:
            buckets = [0] * 30
            for row in rows:
                moment = _parse_dt(row.get("received_at"))
                if moment is not None:
                    buckets[(moment.astimezone(tz).date() - start.date()).days] += 1
            points = [
                {
                    "label": (start.date() + timedelta(days=index)).strftime("%d.%m"),
                    "value": value,
                }
                for index, value in enumerate(buckets)
            ]
        return {"period": period, "total": sum(point["value"] for point in points), "points": points}

    async def dashboard_costs(self) -> dict[str, Any]:
        tz = tz_for(self._settings)
        now = datetime.now(tz)
        start = now - timedelta(days=30)
        rows, _ = await asyncio.to_thread(
            self._store.list_all_requests, date_from=start, date_to=now + timedelta(seconds=1)
        )
        tokens_in = sum(int(row.get("tokens_in") or 0) for row in rows)
        tokens_out = sum(int(row.get("tokens_out") or 0) for row in rows)
        cost = (
            tokens_in / 1_000_000 * self._settings.llm_price_input_per_m
            + tokens_out / 1_000_000 * self._settings.llm_price_output_per_m
        )
        with_tokens = sum(1 for row in rows if (row.get("tokens_in") or 0) + (row.get("tokens_out") or 0) > 0)
        return {
            "period_label": "За последние 30 дней",
            "total_cost_usd": round(cost, 4),
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "avg_cost_per_request_usd": round(cost / with_tokens, 5) if with_tokens else None,
        }

    async def dashboard_monitoring(self) -> dict[str, Any]:
        tz = tz_for(self._settings)
        start, end, _ = period_range("today", tz)
        rows, _ = await asyncio.to_thread(
            self._store.list_all_requests, date_from=start - timedelta(days=30), date_to=end
        )
        # самые активные пользователи за последние 30 дней
        counts: dict[int, int] = {}
        names: dict[int, tuple[str, str]] = {}
        for row in rows:
            user_id = row.get("user_id")
            if user_id is None:
                continue
            counts[int(user_id)] = counts.get(int(user_id), 0) + 1
            names[int(user_id)] = (row.get("user_name") or "", row.get("username") or "")
        top_users = [
            {
                "id": str(user_id),
                "name": names[user_id][0] or f"ID {user_id}",
                "username": names[user_id][1],
                "requests": count,
            }
            for user_id, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:4]
        ]

        queue: dict[str, Any] = {"size": 0, "active_tasks": 0, "avg_wait_sec": 0.0}
        if self._worker is not None:
            try:
                stats = await self._worker.queue_stats()
                queue = {
                    "size": int(stats.get("size") or 0),
                    "active_tasks": int(stats.get("active_tasks") or 0),
                    "avg_wait_sec": round(float(stats.get("avg_wait_sec") or 0.0), 2),
                }
            except Exception:  # noqa: BLE001
                log.exception("Не удалось получить статистику очереди")

        cpu, ram = await asyncio.to_thread(_host_resources)
        services = await self.collect_services()
        return {
            "cpu": cpu,
            "ram": ram,
            "services": services,
            "queue": queue,
            "top_users": top_users,
        }

    # ---------- Подключение / здоровье ----------

    async def collect_services(self) -> list[dict[str, Any]]:
        services: list[dict[str, Any]] = [
            {"key": "backend", "name": "Backend", "status": "online", "latency_ms": 0.0}
        ]
        # RAG Agent
        agent_status = "offline"
        agent_latency: float | None = None
        if self._agent is not None:
            started = time.perf_counter()
            try:
                ok = await self._agent.health()
                agent_latency = round((time.perf_counter() - started) * 1000, 1)
                agent_status = "online" if ok else "degraded"
            except Exception:  # noqa: BLE001
                agent_status = "offline"
        services.append(
            {"key": "rag_agent", "name": "RAG Agent", "status": agent_status, "latency_ms": agent_latency}
        )
        # Database
        db_status = "offline"
        db_latency: float | None = None
        started = time.perf_counter()
        try:
            await asyncio.to_thread(self._ping_db)
            db_latency = round((time.perf_counter() - started) * 1000, 1)
            db_status = "online"
        except Exception:  # noqa: BLE001
            db_status = "offline"
        services.append(
            {"key": "database", "name": "Database", "status": db_status, "latency_ms": db_latency}
        )
        # Opik
        opik_status, opik_latency = await self._opik_status()
        services.append(
            {"key": "opik", "name": "Opik", "status": opik_status, "latency_ms": opik_latency}
        )
        return services

    def _ping_db(self) -> None:
        with psycopg.connect(**self._settings.db_conninfo) as conn:
            conn.execute("SELECT 1")

    async def _opik_status(self) -> tuple[str, float | None]:
        key = self._settings.opik_key_value
        if not key:
            return "offline", None
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                response = await client.get(
                    f"{self._settings.opik_api_url.rstrip('/')}/v1/private/traces",
                    params={"project_name": self._settings.opik_project_name, "size": 1},
                    headers={"Authorization": key, "Comet-Workspace": self._settings.opik_workspace},
                )
            latency = round((time.perf_counter() - started) * 1000, 1)
        except httpx.HTTPError:
            return "offline", None
        if response.status_code < 300:
            return "online", latency
        if response.status_code in (401, 403):
            log.warning("Opik API отклонил ключ (HTTP %s)", response.status_code)
            return "degraded", latency
        return "offline", latency

    async def health(self) -> dict[str, Any]:
        started = time.perf_counter()
        services = await self.collect_services()
        latency = round((time.perf_counter() - started) * 1000, 1)
        states = {service["status"] for service in services}
        status = "ok" if states == {"online"} else "degraded"
        return {
            "status": status,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "latency_ms": latency,
        }

    # ---------- Трассировка / ошибки ----------

    def _opik_url(self, trace_id: str | None) -> str:
        if not trace_id:
            return ""
        template = self._settings.opik_ui_url_template
        try:
            return template.format(
                project=self._settings.opik_project_name, trace_id=trace_id
            )
        except (KeyError, IndexError, ValueError):
            return ""

    def to_trace_summary(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "request_id": row["request_id"],
            "message": row["message"],
            "status": row["status"],
            "created_at": row.get("received_at") or "",
            "duration_sec": round(float(row.get("duration_sec") or 0.0), 2),
            "user_name": row.get("user_name") or None,
        }

    def to_trace_details(self, row: dict[str, Any]) -> dict[str, Any]:
        stages = {stage.get("key"): stage for stage in (row.get("stages") or []) if isinstance(stage, dict)}
        steps: list[dict[str, Any]] = []
        for key in STAGE_ORDER:
            default_title, default_subtitle = STAGE_DEFAULTS[key]
            stage = stages.get(key)
            if stage is None:
                steps.append(
                    {
                        "key": key,
                        "title": default_title,
                        "subtitle": default_subtitle,
                        "duration_sec": None,
                        "status": "skipped",
                        "error": None,
                    }
                )
                continue
            steps.append(
                {
                    "key": key,
                    "title": stage.get("title") or default_title,
                    "subtitle": stage.get("subtitle") or default_subtitle,
                    "duration_sec": stage.get("duration_sec"),
                    "status": stage.get("status") or "success",
                    "error": stage.get("error"),
                }
            )
        trace_id = row.get("opik_trace_id") or ""
        summary = self.to_trace_summary(row)
        return {
            **summary,
            "user_id": str(row["user_id"]) if row.get("user_id") is not None else None,
            "username": row.get("username") or None,
            "steps": steps,
            "opik_trace_id": trace_id,
            "opik_url": self._opik_url(trace_id),
            "tokens_in": int(row.get("tokens_in") or 0),
            "tokens_out": int(row.get("tokens_out") or 0),
        }

    def opik_link(self, row: dict[str, Any]) -> dict[str, Any]:
        trace_id = row.get("opik_trace_id") or ""
        return {
            "request_id": row["request_id"],
            "trace_id": trace_id,
            "url": self._opik_url(trace_id),
        }


def _host_resources() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Реальные CPU/RAM процесса backend'а (psutil). None — метрика недоступна."""
    try:
        import psutil
    except ImportError:
        return None, None
    try:
        cpu_count = psutil.cpu_count(logical=True) or 1
        cpu_percent = psutil.cpu_percent(interval=0.1)
        cpu = {
            "percent": round(cpu_percent, 1),
            "used": round(cpu_count * cpu_percent / 100, 1),
            "total": round(float(cpu_count), 1),
            "unit": "vCPU",
        }
        memory = psutil.virtual_memory()
        ram = {
            "percent": round(memory.percent, 1),
            "used": round(memory.used / 1024**3, 1),
            "total": round(memory.total / 1024**3, 1),
            "unit": "GB",
        }
        return cpu, ram
    except Exception:  # noqa: BLE001
        log.exception("Не удалось получить метрики CPU/RAM")
        return None, None
