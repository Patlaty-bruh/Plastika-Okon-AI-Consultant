"""Пул подключений PostgreSQL для Agent/KnowledgeStore.

Один общий пул на процесс. Каждое соединение при создании получает расширение
pgvector и регистрацию типа `vector`; соединения выдаются через контекстный
менеджер и не разделяются между параллельными запросами.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from psycopg import Connection
from psycopg_pool import ConnectionPool

from rag1c.config import Settings

log = logging.getLogger(__name__)

_POOL: "DatabasePool | None" = None
_POOL_KEY: tuple[object, ...] | None = None
_POOL_LOCK = threading.Lock()


def _configure(conn: Connection) -> None:
    """Подготовить новое соединение пула: pgvector и расширение."""
    from pgvector.psycopg import register_vector

    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    register_vector(conn)


class DatabasePool:
    """Лениво открываемый пул соединений psycopg_pool для агента."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._min_size = max(0, int(settings.db_pool_min_size))
        self._max_size = max(1, self._min_size, int(settings.db_pool_max_size))
        self._pool: ConnectionPool | None = None
        self._lock = threading.Lock()

    @property
    def key(self) -> tuple[object, ...]:
        s = self._settings
        return (
            s.postgres_host,
            s.postgres_port,
            s.postgres_db,
            s.postgres_user,
            s.postgres_password,
            s.db_pool_min_size,
            s.db_pool_max_size,
        )

    def open(self) -> "DatabasePool":
        with self._lock:
            if self._pool is not None:
                return self
            kwargs = dict(self._settings.conninfo_kwargs)
            kwargs["autocommit"] = True
            pool = ConnectionPool(
                "",
                kwargs=kwargs,
                min_size=self._min_size,
                max_size=self._max_size,
                open=False,
                configure=_configure,
                name="consultant-agent",
            )
            try:
                pool.open(wait=True, timeout=float(self._settings.db_wait_seconds))
            except Exception:
                pool.close(timeout=1.0)
                raise
            self._pool = pool
            log.info(
                "Пул БД агента открыт (min=%d, max=%d)",
                self._min_size,
                self._max_size,
            )
            return self

    def close(self, timeout: float = 5.0) -> None:
        with self._lock:
            pool = self._pool
            self._pool = None
        if pool is None:
            return
        try:
            pool.close(timeout=timeout)
            log.info("Пул БД агента закрыт")
        except Exception:  # noqa: BLE001
            log.exception("Ошибка закрытия пула БД агента")

    @contextmanager
    def connection(self) -> Iterator[Connection]:
        pool = self.open()._pool
        assert pool is not None
        with pool.connection() as conn:
            yield conn

    def __enter__(self) -> "DatabasePool":
        return self.open()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def get_database_pool(settings: Settings) -> DatabasePool:
    """Общий пул процесса для настроек подключения (пересоздаётся при смене настроек)."""
    global _POOL, _POOL_KEY
    with _POOL_LOCK:
        key = (
            settings.postgres_host,
            settings.postgres_port,
            settings.postgres_db,
            settings.postgres_user,
            settings.postgres_password,
            settings.db_pool_min_size,
            settings.db_pool_max_size,
        )
        if _POOL is None or _POOL_KEY != key:
            if _POOL is not None:
                _POOL.close()
            _POOL = DatabasePool(settings)
            _POOL_KEY = key
        return _POOL


def open_database_pool(settings: Settings) -> DatabasePool:
    """Открыть общий пул (вызывается при старте приложения)."""
    return get_database_pool(settings).open()


def close_database_pool(timeout: float = 5.0) -> None:
    """Закрыть общий пул процесса (вызывается при остановке приложения)."""
    global _POOL, _POOL_KEY
    with _POOL_LOCK:
        pool = _POOL
        _POOL = None
        _POOL_KEY = None
    if pool is not None:
        pool.close(timeout=timeout)
