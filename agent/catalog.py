"""Каталог процессов документации: нужен LLM №1, чтобы выбирать реальные `process_id`."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

import psycopg

from agent.schemas import ProcessRef
from rag1c.config import Settings
from rag1c.retrieval import RetrievalStorageError
from rag1c.store import KnowledgeStore

log = logging.getLogger(__name__)

ProcessCatalog = Callable[[], list[ProcessRef]]

# Кэш списка процессов в памяти процесса: меняется он только при переиндексации,
# поэтому на каждом сообщении в БД за ним не ходим (см. get_process_catalog).
_cache_lock = threading.Lock()
_cached: list[ProcessRef] | None = None
_cached_key: tuple[object, ...] | None = None
_cached_at: float = 0.0


def load_process_catalog(settings: Settings) -> list[ProcessRef]:
    """Прочитать список процессов из базы знаний (id и название) — запрос в БД."""
    try:
        with KnowledgeStore(settings) as store:
            rows = store.list_processes()
    except (psycopg.Error, OSError) as exc:
        log.exception("Не удалось загрузить каталог процессов")
        raise RetrievalStorageError(f"Не удалось загрузить каталог процессов: {exc}") from exc
    return [ProcessRef(id=row["id"], title=row["title"]) for row in rows]


def _cache_key(settings: Settings) -> tuple[object, ...]:
    return (settings.postgres_host, settings.postgres_port, settings.postgres_db)


def get_process_catalog(
    settings: Settings,
    *,
    ttl: float | None = None,
    force: bool = False,
) -> list[ProcessRef]:
    """Каталог процессов с кэшем в памяти процесса на `ttl` секунд.

    `ttl` по умолчанию — `settings.catalog_ttl_seconds` (`CATALOG_TTL_SECONDS`, 0 — без кэша).
    `force=True` — перечитать из БД сразу (например, после переиндексации).
    """
    global _cached, _cached_key, _cached_at
    ttl = settings.catalog_ttl_seconds if ttl is None else ttl
    key = _cache_key(settings)
    now = time.monotonic()
    with _cache_lock:
        fresh = (
            not force
            and ttl > 0
            and _cached is not None
            and _cached_key == key
            and (now - _cached_at) < ttl
        )
        if fresh:
            return list(_cached or [])

    refs = load_process_catalog(settings)
    with _cache_lock:
        _cached = list(refs)
        _cached_key = key
        _cached_at = time.monotonic()
    if force:
        log.info("Каталог процессов перечитан из БД: процессов %d", len(refs))
    return refs


def clear_process_catalog_cache() -> None:
    """Сбросить кэш каталога (например, после переиндексации документации)."""
    global _cached, _cached_key, _cached_at
    with _cache_lock:
        _cached = None
        _cached_key = None
        _cached_at = 0.0


def load_process_step_options(
    settings: Settings, process_id: int, *, limit: int = 10
) -> list[str]:
    """Короткие подписи шагов процесса для кнопок-подсказок (например, после overview-ответа)."""
    try:
        with KnowledgeStore(settings) as store:
            tree = store.get_process_tree(process_id)
    except Exception:  # noqa: BLE001 — подсказки не должны ломать ответ
        log.warning("Не удалось загрузить шаги процесса %s", process_id, exc_info=True)
        return []
    options: list[str] = []
    seen: set[str] = set()
    for step in tree.get("steps", []):
        title = str(step.get("title") or "").strip()
        if not title:
            continue
        label = title if title.lower().startswith("шаг") else f"Шаг {step.get('order_number')}. {title}"
        if len(label) > 80 or label.lower() in seen:
            continue
        seen.add(label.lower())
        options.append(label)
        if len(options) >= limit:
            break
    return options


def process_step_options(settings: Settings, process_id: int, *, limit: int = 10) -> list[str]:
    """То же, что `load_process_step_options` (публичный псевдоним для agent.py)."""
    return load_process_step_options(settings, process_id, limit=limit)
