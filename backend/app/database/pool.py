"""Пул подключений PostgreSQL для Backend-сервиса.

Один пул на процесс; соединения берутся через контекстный менеджер
`with pool.connection() as conn:` и автоматически возвращаются в пул
(с commit/rollback). Пул открывается в lifespan и закрывается при остановке.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from psycopg import Connection
from psycopg_pool import ConnectionPool

from backend.app.config import BackendSettings

log = logging.getLogger(__name__)


class DatabasePool:
    """Лениво открываемый пул соединений psycopg_pool."""

    def __init__(
        self,
        settings: BackendSettings,
        *,
        min_size: int | None = None,
        max_size: int | None = None,
        name: str = "backend",
    ) -> None:
        self._settings = settings
        self._min_size = max(0, int(min_size if min_size is not None else settings.db_pool_min_size))
        self._max_size = max(
            1,
            self._min_size,
            int(max_size if max_size is not None else settings.db_pool_max_size),
        )
        self._name = f"consultant-{name}"
        self._pool: ConnectionPool | None = None
        self._lock = threading.Lock()

    def open(self) -> "DatabasePool":
        with self._lock:
            if self._pool is not None:
                return self
            pool = ConnectionPool(
                "",
                kwargs=self._settings.db_conninfo,
                min_size=self._min_size,
                max_size=self._max_size,
                open=False,
                name=self._name,
            )
            try:
                pool.open(wait=True, timeout=float(self._settings.db_wait_seconds))
            except Exception:
                pool.close(timeout=1.0)
                raise
            self._pool = pool
            log.info(
                "Пул БД открыт: %s (min=%d, max=%d)",
                self._name,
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
            log.info("Пул БД закрыт: %s", self._name)
        except Exception:  # noqa: BLE001 — пул должен закрываться при любых обстоятельствах
            log.exception("Ошибка закрытия пула БД %s", self._name)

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
