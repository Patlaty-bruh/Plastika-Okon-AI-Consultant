"""Трассировка Opik: одна трасса на сообщение пользователя и спаны по узлам агента.

Включается, если в настройках задан `OPIK_API_KEY` (и `OPIK_ENABLED` не false).
Если ключа нет или библиотека `opik` не установлена, все обёртки работают как no-op,
поэтому трассировка никогда не мешает ответу пользователю.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

from agent.config import AgentSettings

log = logging.getLogger(__name__)

# Сколько максимум ждать отправки трейсов при сбросе (сек): Opik шлёт их в фоне пачками,
# но при закрытой трассе мы досылаем сразу, чтобы трасса появилась в интерфейсе без задержки.
FLUSH_TIMEOUT_SECONDS = 5

# Состояние на процесс: настраивается один раз при создании DocAgent.
_configured = False
_enabled = False
_project_name = "consultant-rag"


class SpanHandle:
    """Обёртка над объектом Opik (трасса или спан): можно дописать output/metadata/usage.

    При выключенной трассировке хранит None — все вызовы `update()` ничего не делают.
    """

    __slots__ = ("_data",)

    def __init__(self, data: Any | None = None) -> None:
        self._data = data

    @property
    def is_active(self) -> bool:
        return self._data is not None

    def update(
        self,
        *,
        output: Any = None,
        metadata: dict[str, Any] | None = None,
        usage: dict[str, int] | None = None,
        model: str | None = None,
    ) -> None:
        if self._data is None:
            return
        patch: dict[str, Any] = {}
        if output is not None:
            patch["output"] = output
        if metadata is not None:
            patch["metadata"] = metadata
        if usage is not None:
            patch["usage"] = usage
        if model is not None:
            patch["model"] = model
        if not patch:
            return
        try:
            self._data.update(**patch)
        except Exception:  # noqa: BLE001 — трассировка не должна ломать агента
            log.warning("Opik: не удалось обновить данные спана", exc_info=True)


def configure_tracing(settings: AgentSettings, *, force: bool = False) -> bool:
    """Включить трассировку Opik (один раз на процесс; повторные вызовы — no-op)."""
    global _configured, _enabled, _project_name
    if _configured and not force:
        return _enabled
    _configured = True
    _enabled = False
    _project_name = (settings.opik_project_name or "").strip() or "consultant-rag"

    if not settings.opik_enabled:
        log.info("Opik: трассировка выключена (OPIK_ENABLED=false)")
        return False
    api_key = settings.opik_api_key_value
    if not api_key:
        log.info("Opik: трассировка выключена (не задан OPIK_API_KEY)")
        return False
    try:
        import opik
    except ImportError:
        log.warning("Opik: библиотека opik не установлена — трассировка выключена")
        return False

    # Ключ, проект и таймаут сброса передаём через окружение: opik.configure() интерактивен
    # (спрашивает workspace) и пишет файл конфигурации в домашний каталог, что не подходит
    # для контейнера.
    os.environ.setdefault("OPIK_API_KEY", api_key)
    os.environ.setdefault("OPIK_PROJECT_NAME", _project_name)
    os.environ.setdefault("OPIK_DEFAULT_FLUSH_TIMEOUT", str(FLUSH_TIMEOUT_SECONDS))
    os.environ.setdefault("OPIK_SENTRY_ENABLE", "false")
    try:
        opik.set_tracing_active(True)
    except Exception:  # noqa: BLE001
        log.warning("Opik: не удалось включить трассировку", exc_info=True)
        return False

    _enabled = True
    log.info("Opik: трассировка включена, проект %s", _project_name)
    return True


def reset_tracing() -> None:
    """Сбросить состояние настройки (для тестов)."""
    global _configured, _enabled
    _configured = False
    _enabled = False


def is_enabled() -> bool:
    return _enabled


def flush_tracing() -> None:
    """Дослать накопленные трейсы (при остановке сервиса)."""
    if not _enabled:
        return
    try:
        import opik

        opik.flush_tracker()
    except Exception:  # noqa: BLE001
        log.warning("Opik: не удалось дослать трейсы", exc_info=True)


def current_span_name() -> str | None:
    """Имя текущего открытого спана Opik (чтобы дочерний спан мог построить имя от родителя)."""
    if not _enabled:
        return None
    try:
        import opik

        data = opik.opik_context.get_current_span_data()
    except Exception:  # noqa: BLE001
        return None
    return getattr(data, "name", None) if data is not None else None


def current_trace_id() -> str | None:
    """ID текущей Opik-трассы (или None, если трассировка выключена)."""
    if not _enabled:
        return None
    try:
        import opik

        data = opik.opik_context.get_current_trace_data()
        trace_id = getattr(data, "id", None)
        return str(trace_id) if trace_id else None
    except Exception as exc:  # noqa: BLE001 — трассировка не должна ломать агента
        log.debug("Opik: не удалось получить trace_id: %s", exc)
        return None


@contextmanager
def _managed(factory: Callable[[], Any], name: str) -> Iterator[SpanHandle]:
    """Открыть контекст Opik; при любой ошибке трассировки вернуть пустую обёртку."""
    if not _enabled:
        yield SpanHandle(None)
        return
    try:
        manager = factory()
        data = manager.__enter__()
    except Exception:  # noqa: BLE001
        log.warning("Opik: не удалось открыть «%s» — шаг не трассируется", name, exc_info=True)
        yield SpanHandle(None)
        return
    try:
        yield SpanHandle(data)
    except BaseException:
        try:
            manager.__exit__(*sys.exc_info())
        except Exception:  # noqa: BLE001
            log.warning("Opik: не удалось закрыть «%s»", name, exc_info=True)
        raise
    else:
        try:
            manager.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            log.warning("Opik: не удалось закрыть «%s»", name, exc_info=True)


def trace(
    name: str,
    *,
    input: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    flush: bool = False,
) -> AbstractContextManager[SpanHandle]:
    """Начать трассу Opik (верхний уровень: один ход пользователя)."""

    def factory() -> Any:
        import opik

        return opik.start_as_current_trace(
            name=name,
            input=input,
            tags=tags,
            metadata=metadata,
            project_name=_project_name,
            flush=flush,
        )

    return _managed(factory, name)


def span(
    name: str,
    *,
    type: str = "general",
    input: dict[str, Any] | None = None,
    output: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    model: str | None = None,
    provider: str | None = None,
) -> AbstractContextManager[SpanHandle]:
    """Начать спан внутри текущей трассы (узел агента или вызов LLM)."""

    def factory() -> Any:
        import opik

        return opik.start_as_current_span(
            name=name,
            type=type,
            input=input,
            output=output,
            tags=tags,
            metadata=metadata,
            model=model,
            provider=provider,
            project_name=_project_name,
        )

    return _managed(factory, name)
