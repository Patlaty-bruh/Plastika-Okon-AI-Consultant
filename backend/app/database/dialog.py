"""Хранилище истории и state Telegram-диалогов.

Отдельные служебные таблицы (`telegram_chats`, `telegram_messages`, `telegram_updates`,
`telegram_clarifications`); таблицы базы знаний (`processes`, `steps`, `chunks`, `images`) не меняются.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from agent.schemas import Message
from backend.app.config import BackendSettings
from backend.app.database.pool import DatabasePool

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
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    cleared_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_telegram_messages_chat
    ON telegram_messages (chat_id, id);

-- Мягкая очистка контекста (/clearcontext): старые сообщения остаются для аудита,
-- но load_dialog их больше не видит.
ALTER TABLE telegram_messages ADD COLUMN IF NOT EXISTS cleared_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS telegram_updates (
    update_id   BIGINT PRIMARY KEY,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS telegram_clarifications (
    id                    TEXT PRIMARY KEY,
    chat_id               BIGINT NOT NULL,
    message_id            BIGINT,
    original_message      TEXT NOT NULL,
    clarification_message TEXT NOT NULL DEFAULT '',
    topic_options         JSONB NOT NULL DEFAULT '[]'::jsonb,
    status                TEXT NOT NULL DEFAULT 'active'
                          CHECK (status IN ('active', 'consumed', 'cancelled')),
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at             TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_telegram_clarifications_chat
    ON telegram_clarifications (chat_id, status, created_at DESC);
"""

_CLARIFICATION_COLUMNS = (
    "id, chat_id, message_id, original_message, clarification_message, topic_options, status, created_at"
)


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


class ClarificationIndexError(IndexError):
    """Выбран несуществующий или некорректный вариант уточнения."""


class DialogStore:
    """История сообщений, state, обработанные update_id и ожидающие уточнения по chat_id."""

    def __init__(self, settings: BackendSettings, *, pool: DatabasePool | None = None) -> None:
        self._settings = settings
        self._pool = pool or DatabasePool(settings, name="dialog")

    def init_schema(self) -> None:
        with self._pool.connection() as conn:
            conn.execute(SCHEMA_SQL)

    def register_update(self, update_id: int) -> bool:
        """True — update новый; False — уже обрабатывался (повторная доставка Telegram)."""
        with self._pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO telegram_updates (update_id) VALUES (%s) "
                "ON CONFLICT (update_id) DO NOTHING RETURNING update_id",
                (update_id,),
            ).fetchone()
        return row is not None

    def load_dialog(self, chat_id: int, limit: int) -> tuple[list[Message], dict[str, Any]]:
        """Последние `limit` сообщений (в хронологическом порядке) и state диалога."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT role, content FROM ("
                "  SELECT id, role, content FROM telegram_messages "
                "  WHERE chat_id = %s AND cleared_at IS NULL ORDER BY id DESC LIMIT %s"
                ") last_messages ORDER BY id",
                (chat_id, limit),
            ).fetchall()
            state_row = conn.execute(
                "SELECT state FROM telegram_chats WHERE chat_id = %s", (chat_id,)
            ).fetchone()
        history = [Message(role=role, content=content) for role, content in rows]
        state = dict(state_row[0]) if state_row and isinstance(state_row[0], dict) else {}
        return history, state

    def clear_dialog(self, chat_id: int) -> int:
        """Очистить контекст диалога: мягко скрыть сообщения и сбросить state.

        Строки `telegram_messages` не удаляются (остаются для аудита), но получают
        `cleared_at` и больше не попадают в историю агента. Активные уточнения
        отменяются. Возвращает число скрытых сообщений.
        """
        with self._pool.connection() as conn:
            with conn.transaction():
                cursor = conn.execute(
                    "UPDATE telegram_messages SET cleared_at = now() "
                    "WHERE chat_id = %s AND cleared_at IS NULL",
                    (chat_id,),
                )
                cleared = cursor.rowcount or 0
                conn.execute(
                    "INSERT INTO telegram_chats (chat_id, state, updated_at) "
                    "VALUES (%s, '{}'::jsonb, now()) "
                    "ON CONFLICT (chat_id) DO UPDATE SET state = '{}'::jsonb, updated_at = now()",
                    (chat_id,),
                )
                conn.execute(
                    "UPDATE telegram_clarifications SET status = 'cancelled', closed_at = now() "
                    "WHERE chat_id = %s AND status = 'active'",
                    (chat_id,),
                )
        return cleared

    def save_turn(
        self, chat_id: int, user_message: str, assistant_message: str, state: dict[str, Any]
    ) -> None:
        """Сохранить пару сообщений и обновлённый state одной транзакцией."""
        with self._pool.connection() as conn:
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

    def save_assistant(self, chat_id: int, assistant_message: str, state: dict[str, Any]) -> None:
        """Сохранить только ответ ассистента (продолжение после выбора темы кнопкой)."""
        with self._pool.connection() as conn:
            with conn.transaction():
                conn.execute(
                    "INSERT INTO telegram_messages (chat_id, role, content) VALUES (%s, 'assistant', %s)",
                    (chat_id, assistant_message),
                )
                conn.execute(
                    "INSERT INTO telegram_chats (chat_id, state, updated_at) VALUES (%s, %s, now()) "
                    "ON CONFLICT (chat_id) DO UPDATE SET state = EXCLUDED.state, updated_at = now()",
                    (chat_id, Jsonb(state)),
                )

    # --- ожидающие уточнения темы ---

    def create_clarification(
        self,
        clarification_id: str,
        chat_id: int,
        message_id: int | None,
        original_message: str,
        clarification_message: str,
        topic_options: list[dict[str, Any]],
    ) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO telegram_clarifications "
                "(id, chat_id, message_id, original_message, clarification_message, topic_options) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    clarification_id,
                    chat_id,
                    message_id,
                    original_message,
                    clarification_message,
                    Jsonb(topic_options),
                ),
            )

    def set_clarification_message_id(self, clarification_id: str, message_id: int) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE telegram_clarifications SET message_id = %s WHERE id = %s",
                (message_id, clarification_id),
            )

    def cancel_clarification(self, clarification_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE telegram_clarifications SET status = 'cancelled', closed_at = now() "
                "WHERE id = %s AND status = 'active'",
                (clarification_id,),
            )

    def cancel_pending_clarifications(self, chat_id: int) -> list[dict[str, Any]]:
        """Атомарно отменить все активные уточнения чата; вернуть отменённые (свежие первыми)."""
        with self._pool.connection() as conn:
            rows = conn.execute(
                "UPDATE telegram_clarifications SET status = 'cancelled', closed_at = now() "
                "WHERE chat_id = %s AND status = 'active' "
                "  AND created_at > now() - make_interval(secs => %s) "
                f"RETURNING {_CLARIFICATION_COLUMNS}",
                (chat_id, self._settings.clarification_ttl_seconds),
            ).fetchall()
        items = [_clarification_row(row) for row in rows]
        items.sort(key=lambda item: item["created_at"] or "", reverse=True)
        return items

    def get_clarification(self, clarification_id: str, chat_id: int) -> dict[str, Any] | None:
        """Прочитать активное уточнение (без изменения статуса) для перелистывания кнопок."""
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT " + _CLARIFICATION_COLUMNS + " FROM telegram_clarifications "
                "WHERE id = %s AND chat_id = %s AND status = 'active' "
                "  AND created_at > now() - make_interval(secs => %s)",
                (clarification_id, chat_id, self._settings.clarification_ttl_seconds),
            ).fetchone()
        return _clarification_row(row) if row else None

    def consume_clarification(
        self, clarification_id: str, chat_id: int, index: int | None = None
    ) -> dict[str, Any] | None:
        """Атомарно забрать активное уточнение, проверив выбранный вариант.

        None — не найдено, чужое, устарело или уже использовано;
        ClarificationIndexError — вариант некорректен (уточнение остаётся active).
        """
        with self._pool.connection() as conn:
            with conn.transaction():
                row = conn.execute(
                    "SELECT " + _CLARIFICATION_COLUMNS + " FROM telegram_clarifications "
                    "WHERE id = %s AND chat_id = %s AND status = 'active' "
                    "  AND created_at > now() - make_interval(secs => %s) FOR UPDATE",
                    (clarification_id, chat_id, self._settings.clarification_ttl_seconds),
                ).fetchone()
                if row is None:
                    return None
                data = _clarification_row(row)
                options = data.get("topic_options") or []
                if index is not None:
                    if index < 0 or index >= len(options):
                        raise ClarificationIndexError(index)
                    option = options[index]
                    if not isinstance(option, dict) or not str(option.get("title") or "").strip():
                        raise ClarificationIndexError(index)
                    if option.get("process_id") is None and option.get("step_process_id") is None:
                        # текстовый вариант-продолжение допустим, если title уже проверен
                        pass
                updated = conn.execute(
                    "UPDATE telegram_clarifications SET status = 'consumed', closed_at = now() "
                    "WHERE id = %s AND chat_id = %s RETURNING " + _CLARIFICATION_COLUMNS,
                    (clarification_id, chat_id),
                ).fetchone()
        return _clarification_row(updated) if updated else None


def _clarification_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "chat_id": row[1],
        "message_id": row[2],
        "original_message": row[3],
        "clarification_message": row[4],
        "topic_options": list(row[5] or []),
        "status": row[6],
        "created_at": row[7].isoformat() if hasattr(row[7], "isoformat") else row[7],
    }
