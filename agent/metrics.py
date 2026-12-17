"""Сбор метрик обработки одного сообщения агентом (для трассировки админ-панели).

Метрики собираются в контекстной переменной: один вызов `process_message` — один
`MetricsCollector`. LLM-клиент и стадии агента пишут в коллектор, а в конце из него
собирается `AgentMetrics`, который возвращается backend'у вместе с `AgentResult`.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator


@dataclass
class MetricsCollector:
    """Накопитель метрик одного сообщения."""

    llm_calls: int = 0
    llm_sec: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    database_sec: float = 0.0
    chunks_found: int | None = None
    steps_found: int | None = None
    processes_found: int | None = None


_collector: ContextVar[MetricsCollector | None] = ContextVar("agent_metrics", default=None)


@contextmanager
def collect_metrics() -> Iterator[MetricsCollector]:
    """Начать сбор метрик для текущего сообщения."""
    collector = MetricsCollector()
    token = _collector.set(collector)
    try:
        yield collector
    finally:
        _collector.reset(token)


def record_llm_call(duration_sec: float, usage: dict[str, int] | None) -> None:
    """Записать один вызов LLM: длительность и токены (если LLM их вернула)."""
    collector = _collector.get()
    if collector is None:
        return
    collector.llm_calls += 1
    collector.llm_sec += max(0.0, duration_sec)
    if usage:
        collector.tokens_in += int(usage.get("input_tokens") or 0)
        collector.tokens_out += int(usage.get("output_tokens") or 0)


def add_database_time(duration_sec: float) -> None:
    """Добавить время, потраченное на поиск по базе знаний (retrieval)."""
    collector = _collector.get()
    if collector is None:
        return
    collector.database_sec += max(0.0, duration_sec)


def set_found(chunks: int, steps: int, processes: int) -> None:
    """Записать, сколько материалов найдено по итогам поиска."""
    collector = _collector.get()
    if collector is None:
        return
    collector.chunks_found = chunks
    collector.steps_found = steps
    collector.processes_found = processes


class timer:
    """Контекстный менеджер: измеряет длительность блока (для фаз, без записи в коллектор)."""

    def __init__(self) -> None:
        self.elapsed = 0.0
        self._start = 0.0

    def __enter__(self) -> "timer":
        self._start = time.perf_counter()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.elapsed = time.perf_counter() - self._start
