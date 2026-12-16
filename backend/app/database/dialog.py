"""Хранилище истории и state Telegram-диалогов.

Отдельные служебные таблицы (`telegram_chats`, `telegram_messages`, `telegram_updates`);
таблицы базы знаний (`processes`, `steps`, `chunks`, `images`) не меняются.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from agent.schemas import Message
from backend.app.config import BackendSettings

log = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS telegram_chats (
    chat_id    BIGINT PRIMARY KEY,
    state      JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS telegram_messages (
    id         BIGSERIAL PRIMARY KEY,
    chat_id    BIGINT NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content    TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_telegram_messages_chat
    ON telegram_messages (chat_id, id);

CREATE TABLE IF NOT EXISTS telegram_updates (
    update_id   BIGINT PRIMARY KEY,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def wait_for_database(settings: BackendSettings, *, timeout: float | None = None, interval: float = 2.0) -> None:
    """Дождаться готовности PostgreSQL перед подключением."""
    deadline = time.monotonic() + (timeout if timeout is not None else settings.db_wait_seconds)
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(**settings.db_conninfo) as conn:
                conn.execute("SELECT 1")
            log.info("БД доступна: %s:%s/%s", settings.db_host, settings.db_port, settings.db_name)
            return
        except psycopg.Error as exc:
            last_error = exc
            log.info("БД ещё не готова (%s) — повтор через %.0f с", type(exc).__name__, interval)
            time.sleep(interval)
    raise RuntimeError(f"БД недоступна за {timeout or settings.db_wait_seconds:.0f} с: {last_error}")


class DialogStore:
    """История сообщений, state и обработанные update_id по chat_id в PostgreSQL."""

    def __init__(self, settings: BackendSettings) -> None:
        self._settings = settings

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(**self._settings.db_conninfo)

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(SCHEMA_SQL)

    def register_update(self, update_id: int) -> bool:
        """True — update новый; False — уже обрабатывался (повторная доставка Telegram)."""
        with self._connect() as conn:
            row = conn.execute(
                "INSERT INTO telegram_updates (update_id) VALUES (%s) "
                "ON CONFLICT (update_id) DO NOTHING RETURNING update_id",
                (update_id,),
            ).fetchone()
        return row is not None

    def load_dialog(self, chat_id: int, limit: int) -> tuple[list[Message], dict[str, Any]]:
        """Последние `limit` сообщений (в хронологическом порядке) и state диалога."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT role, content FROM ("
                "  SELECT id, role, content FROM telegram_messages "
                "  WHERE chat_id = %s ORDER BY id DESC LIMIT %s"
                ") last_messages ORDER BY id",
                (chat_id, limit),
            ).fetchall()
            state_row = conn.execute(
                "SELECT state FROM telegram_chats WHERE chat_id = %s", (chat_id,)
            ).fetchone()
        history = [Message(role=role, content=content) for role, content in rows]
        state = dict(state_row[0]) if state_row and isinstance(state_row[0], dict) else {}
        return history, state

    def save_turn(
        self, chat_id: int, user_message: str, assistant_message: str, state: dict[str, Any]
    ) -> None:
        """Сохранить пару сообщений и обновлённый state одной транзакцией."""
        with self._connect() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO telegram_messages (chat_id, role, content) VALUES (%s, 'user', %s)",
                    (chat_id, user_message),
                )
                conn.execute(
                    "INSERT INTO telegram_messages (chat_id, role, content) VALUES (%s, 'assistant', %s)",
                    (chat_id, assistant_message),
                )
                conn.execute(
                    "INSERT INTO telegram_chats (chat_id, state, updated_at) VALUES (%s, %s, now()) "
                    "ON CONFLICT (chat_id) DO UPDATE SET state = EXCLUDED.state, updated_at = now()",
                    (chat_id, Jsonb(state)),
                )
