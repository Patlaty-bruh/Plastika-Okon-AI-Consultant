"""Каталог процессов документации: нужен LLM №1, чтобы выбирать реальные `process_id`."""

from __future__ import annotations

import logging
from collections.abc import Callable

import psycopg

from agent.schemas import ProcessRef
from rag1c.config import Settings
from rag1c.retrieval import RetrievalStorageError
from rag1c.store import KnowledgeStore

log = logging.getLogger(__name__)

ProcessCatalog = Callable[[], list[ProcessRef]]


def load_process_catalog(settings: Settings) -> list[ProcessRef]:
    """Прочитать список процессов из базы знаний (id и название)."""
    try:
        with KnowledgeStore(settings) as store:
            rows = store.list_processes()
    except (psycopg.Error, OSError) as exc:
        log.exception("Не удалось загрузить каталог процессов")
        raise RetrievalStorageError(f"Не удалось загрузить каталог процессов: {exc}") from exc
    return [ProcessRef(id=row["id"], title=row["title"]) for row in rows]
