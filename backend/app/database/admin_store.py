"""Хранилище данных админ-панели: пользователи Telegram-бота и журнал запросов.

Отдельные таблицы в той же БД, что и база знаний/диалоги (`telegram_users`, `request_log`).
Таблицы базы знаний не меняются. Все методы синхронные: из async-кода вызываются
через `asyncio.to_thread`.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Iterable, Sequence

import psycopg

from backend.app.config import BackendSettings
from backend.app.database.pool import DatabasePool

log = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS telegram_users (
    telegram_id      BIGINT PRIMARY KEY,
    name             TEXT NOT NULL DEFAULT '',
    username         TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'blocked')),
    source           TEXT NOT NULL DEFAULT 'admin' CHECK (source IN ('env', 'admin')),
    added_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_activity_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS request_log (
    request_id         TEXT PRIMARY KEY,
    chat_id            BIGINT,
    user_id            BIGINT,
    user_name          TEXT NOT NULL DEFAULT '',
    username           TEXT NOT NULL DEFAULT '',
    message            TEXT NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('success', 'not_found', 'error')),
    agent_status       TEXT,
    error              TEXT,
    received_at        TIMESTAMPTZ NOT NULL,
    queued_at          TIMESTAMPTZ,
    started_at         TIMESTAMPTZ,
    finished_at        TIMESTAMPTZ,
    duration_sec       DOUBLE PRECISION,
    queue_wait_sec     DOUBLE PRECISION,
    agent_sec          DOUBLE PRECISION,
    send_sec           DOUBLE PRECISION,
    db_sec             DOUBLE PRECISION,
    llm_sec            DOUBLE PRECISION,
    llm_calls          INTEGER,
    tokens_in          INTEGER DEFAULT 0,
    tokens_out         INTEGER DEFAULT 0,
    opik_trace_id      TEXT,
    attachments_count  INTEGER DEFAULT 0,
    routing            JSONB,
    stages             JSONB NOT NULL DEFAULT '[]'::jsonb
);

ALTER TABLE request_log ADD COLUMN IF NOT EXISTS routing JSONB;

CREATE INDEX IF NOT EXISTS idx_request_log_received ON request_log (received_at DESC);
CREATE INDEX IF NOT EXISTS idx_request_log_user ON request_log (user_id, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_request_log_status ON request_log (status);
"""


class UserAlreadyExists(RuntimeError):
    """Пользователь с таким Telegram ID уже есть в таблице."""


class AdminStore:
    """Пользователи бота (доступ, блокировка) и журнал запросов для админ-панели."""

    def __init__(self, settings: BackendSettings, *, pool: DatabasePool | None = None) -> None:
        self._settings = settings
        self._pool = pool or DatabasePool(settings, name="admin")

    def init_schema(self) -> None:
        with self._pool.connection() as conn:
            conn.execute(SCHEMA_SQL)

    # ---------- пользователи ----------

    def sync_env_users(self, ids: Iterable[int]) -> int:
        """Добавить разрешённые из .env ID в таблицу (существующие статусы не трогаем)."""
        added = 0
        with self._pool.connection() as conn:
            for telegram_id in ids:
                row = conn.execute(
                    "INSERT INTO telegram_users (telegram_id, status, source) VALUES (%s, 'active', 'env') "
                    "ON CONFLICT (telegram_id) DO NOTHING RETURNING telegram_id",
                    (int(telegram_id),),
                ).fetchone()
                if row is not None:
                    added += 1
        return added

    def is_allowed(self, ids: Sequence[int]) -> bool | None:
        """Есть ли доступ у одного из ID.

        None — в таблице нет ни одной записи для этих ID (решение принимает .env-список);
        True — есть активная запись; False — записи есть, но все заблокированы.
        """
        candidates = [int(item) for item in ids if isinstance(item, int)]
        if not candidates:
            return False
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT status FROM telegram_users WHERE telegram_id = ANY(%s)", (candidates,)
            ).fetchall()
        if not rows:
            return None
        return any(status == "active" for (status,) in rows)

    def touch_user(self, telegram_id: int, name: str, username: str) -> None:
        """Отметить активность; нового пользователя создаёт активным.

        Имя и username из Telegram подтягиваются только для пользователей,
        которых админ не редактировал вручную (`source = 'admin'`): ручные
        правки из админ-панели не должны затираться данными профиля Telegram.
        """
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO telegram_users (telegram_id, name, username, status, source, last_activity_at) "
                "VALUES (%s, %s, %s, 'active', 'env', now()) "
                "ON CONFLICT (telegram_id) DO UPDATE SET "
                "  name = CASE WHEN telegram_users.source = 'admin' THEN telegram_users.name "
                "              ELSE COALESCE(NULLIF(EXCLUDED.name, ''), telegram_users.name) END, "
                "  username = CASE WHEN telegram_users.source = 'admin' THEN telegram_users.username "
                "                  ELSE COALESCE(NULLIF(EXCLUDED.username, ''), telegram_users.username) END, "
                "  last_activity_at = now()",
                (telegram_id, name or "", username or ""),
            )

    def add_user(self, telegram_id: int, name: str = "", username: str = "") -> dict[str, Any]:
        with self._pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO telegram_users (telegram_id, name, username, status, source) "
                "VALUES (%s, %s, %s, 'active', 'admin') "
                "ON CONFLICT (telegram_id) DO NOTHING RETURNING telegram_id",
                (telegram_id, name, username),
            ).fetchone()
        if row is None:
            raise UserAlreadyExists(telegram_id)
        return self.get_user(telegram_id) or {}

    def update_user(self, telegram_id: int, name: str = "", username: str = "") -> dict[str, Any] | None:
        """Обновить имя и username пользователя; None — пользователь не найден.

        `source = 'admin'` помечает профиль как отредактированный вручную,
        чтобы последующие сообщения не перезаписывали его данными Telegram.
        """
        with self._pool.connection() as conn:
            row = conn.execute(
                "UPDATE telegram_users SET name = %s, username = %s, source = 'admin' "
                "WHERE telegram_id = %s RETURNING telegram_id",
                (name, username, telegram_id),
            ).fetchone()
        if row is None:
            return None
        return self.get_user(telegram_id)

    def set_user_status(self, telegram_id: int, status: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "UPDATE telegram_users SET status = %s WHERE telegram_id = %s RETURNING telegram_id",
                (status, telegram_id),
            ).fetchone()
        if row is None:
            return None
        return self.get_user(telegram_id)

    def get_user(self, telegram_id: int) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            cur = conn.execute(
                "SELECT u.telegram_id, u.name, u.username, u.status, u.source, u.added_at, "
                "  GREATEST(u.last_activity_at, "
                "    (SELECT max(r.received_at) FROM request_log r WHERE r.user_id = u.telegram_id)) "
                "    AS last_activity_at, "
                "  (SELECT count(*) FROM request_log r WHERE r.user_id = u.telegram_id) AS requests_count "
                "FROM telegram_users u WHERE u.telegram_id = %s",
                (telegram_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return _user_dict(cur, row)

    def list_users(
        self, *, search: str = "", status: str = "", page: int = 1, page_size: int = 20
    ) -> tuple[list[dict[str, Any]], int]:
        pattern = f"%{search.strip()}%"
        where = [
            "(%s = '' OR u.name ILIKE %s OR u.username ILIKE %s OR u.telegram_id::text ILIKE %s)",
            "(%s = '' OR u.status = %s)",
        ]
        params: list[Any] = [search.strip(), pattern, pattern, pattern, status, status]
        where_sql = " WHERE " + " AND ".join(where)
        offset = (page - 1) * page_size
        with self._pool.connection() as conn:
            total = conn.execute(
                "SELECT count(*) FROM telegram_users u" + where_sql, params
            ).fetchone()[0]
            cur = conn.execute(
                "SELECT u.telegram_id, u.name, u.username, u.status, u.source, u.added_at, "
                "  GREATEST(u.last_activity_at, "
                "    (SELECT max(r.received_at) FROM request_log r WHERE r.user_id = u.telegram_id)) "
                "    AS last_activity_at, "
                "  (SELECT count(*) FROM request_log r WHERE r.user_id = u.telegram_id) AS requests_count "
                "FROM telegram_users u" + where_sql +
                " ORDER BY COALESCE(u.last_activity_at, u.added_at) DESC, u.telegram_id "
                " LIMIT %s OFFSET %s",
                [*params, page_size, offset],
            )
            items = [_user_dict(cur, row) for row in cur.fetchall()]
        return items, int(total)

    # ---------- журнал запросов ----------

    def save_request(self, record: dict[str, Any]) -> None:
        columns = (
            "request_id", "chat_id", "user_id", "user_name", "username", "message", "status",
            "agent_status", "error", "received_at", "queued_at", "started_at", "finished_at",
            "duration_sec", "queue_wait_sec", "agent_sec", "send_sec", "db_sec", "llm_sec",
            "llm_calls", "tokens_in", "tokens_out", "opik_trace_id", "attachments_count",
            "routing", "stages",
        )
        values = []
        for column in columns:
            value = record.get(column)
            if column == "stages":
                from psycopg.types.json import Jsonb

                value = Jsonb(value or [])
            elif column == "routing":
                from psycopg.types.json import Jsonb

                value = Jsonb(value) if value is not None else None
            values.append(value)
        placeholders = ", ".join(["%s"] * len(columns))
        with self._pool.connection() as conn:
            conn.execute(
                f"INSERT INTO request_log ({', '.join(columns)}) VALUES ({placeholders}) "
                "ON CONFLICT (request_id) DO NOTHING",
                values,
            )

    def _request_query(
        self,
        *,
        search: str = "",
        status: str = "",
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        user_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = []
        params: list[Any] = []
        text = search.strip()
        if text:
            where.append("(r.request_id ILIKE %s OR r.message ILIKE %s)")
            params += [f"%{text}%", f"%{text}%"]
        if status:
            where.append("r.status = %s")
            params.append(status)
        if date_from is not None:
            where.append("r.received_at >= %s")
            params.append(date_from)
        if date_to is not None:
            where.append("r.received_at < %s")
            params.append(date_to)
        if user_id is not None:
            where.append("r.user_id = %s")
            params.append(user_id)
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        with self._pool.connection() as conn:
            total = conn.execute(
                "SELECT count(*) FROM request_log r" + where_sql, params
            ).fetchone()[0]
            cur = conn.execute(
                "SELECT r.*, "
                "  CASE WHEN u.telegram_id IS NOT NULL THEN u.name ELSE r.user_name END AS user_name, "
                "  CASE WHEN u.telegram_id IS NOT NULL THEN u.username ELSE r.username END AS username "
                "FROM request_log r LEFT JOIN telegram_users u ON u.telegram_id = r.user_id"
                + where_sql +
                " ORDER BY r.received_at DESC, r.request_id DESC LIMIT %s OFFSET %s",
                [*params, limit, offset],
            )
            items = _rows_to_dicts(cur)
        return items, int(total)

    def list_requests(
        self,
        *,
        search: str = "",
        status: str = "",
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        return self._request_query(
            search=search, status=status, date_from=date_from, date_to=date_to,
            limit=page_size, offset=(page - 1) * page_size,
        )

    def list_all_requests(
        self,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        limit: int = 5000,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        return self._request_query(date_from=date_from, date_to=date_to, limit=limit, offset=offset)

    def get_request(self, request_id: str) -> dict[str, Any] | None:
        with self._pool.connection() as conn:
            cur = conn.execute(
                "SELECT r.*, "
                "  CASE WHEN u.telegram_id IS NOT NULL THEN u.name ELSE r.user_name END AS user_name, "
                "  CASE WHEN u.telegram_id IS NOT NULL THEN u.username ELSE r.username END AS username "
                "FROM request_log r LEFT JOIN telegram_users u ON u.telegram_id = r.user_id "
                "WHERE r.request_id = %s",
                (request_id,),
            )
            rows = _rows_to_dicts(cur)
        return rows[0] if rows else None

    def user_requests(
        self, telegram_id: int, *, page: int = 1, page_size: int = 50
    ) -> tuple[list[dict[str, Any]], int]:
        return self._request_query(
            user_id=telegram_id, limit=page_size, offset=(page - 1) * page_size
        )

    def list_errors(
        self,
        *,
        component: str = "",
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        """Ошибки из журнала запросов: этапы со статусом error и запросы со статусом error."""
        where = ["(status = 'error' OR stages @> '[{\"status\": \"error\"}]'::jsonb)"]
        params: list[Any] = []
        if date_from is not None:
            where.append("received_at >= %s")
            params.append(date_from)
        if date_to is not None:
            where.append("received_at < %s")
            params.append(date_to)
        with self._pool.connection() as conn:
            cur = conn.execute(
                "SELECT * FROM request_log WHERE " + " AND ".join(where) +
                " ORDER BY received_at DESC LIMIT 5000",
                params,
            )
            rows = _rows_to_dicts(cur)
        errors: list[dict[str, Any]] = []
        for row in rows:
            stages = row.get("stages") or []
            stage_errors = []
            for stage in stages:
                if isinstance(stage, dict) and stage.get("status") == "error":
                    stage_errors.append(stage)
            if stage_errors:
                for stage in stage_errors:
                    errors.append(
                        {
                            "request_id": row["request_id"],
                            "component": stage.get("key") or "unknown",
                            "title": stage.get("title") or "",
                            "message": stage.get("error") or "Ошибка этапа",
                            "created_at": stage.get("finished_at") or _iso(row.get("received_at")),
                            "stage_title": stage.get("subtitle") or "",
                        }
                    )
            elif row.get("status") == "error":
                errors.append(
                    {
                        "request_id": row["request_id"],
                        "component": "backend",
                        "title": "Backend",
                        "message": row.get("error") or "Ошибка обработки запроса",
                        "created_at": _iso(row.get("finished_at") or row.get("received_at")),
                        "stage_title": "",
                    }
                )
        if component:
            errors = [item for item in errors if item["component"] == component]
        total = len(errors)
        start = (page - 1) * page_size
        return errors[start:start + page_size], total

    def queue_avg_wait(self, limit: int = 100) -> float | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT avg(queue_wait_sec) FROM ("
                "  SELECT queue_wait_sec FROM request_log "
                "  WHERE queue_wait_sec IS NOT NULL ORDER BY received_at DESC LIMIT %s"
                ") recent",
                (limit,),
            ).fetchone()
        return float(row[0]) if row and row[0] is not None else None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _user_dict(cur: psycopg.Cursor, row: tuple[Any, ...]) -> dict[str, Any]:
    record = dict(zip([column.name for column in cur.description], row))
    return {
        "telegram_id": record["telegram_id"],
        "name": record["name"],
        "username": record["username"],
        "status": record["status"],
        "source": record["source"],
        "added_at": _iso(record["added_at"]),
        "last_activity_at": _iso(record["last_activity_at"]),
        "requests_count": int(record["requests_count"] or 0),
    }


def _rows_to_dicts(cur: psycopg.Cursor) -> list[dict[str, Any]]:
    columns = [column.name for column in cur.description]
    result: list[dict[str, Any]] = []
    for row in cur.fetchall():
        record = dict(zip(columns, row))
        for key in ("received_at", "queued_at", "started_at", "finished_at"):
            if key in record:
                record[key] = _iso(record[key])
        result.append(record)
    return result
