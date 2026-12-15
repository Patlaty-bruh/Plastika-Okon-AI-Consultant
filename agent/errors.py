"""Исключения ядра агента.

Технические ошибки не маскируются под `not_found`: они логируются и пробрасываются выше
по стеку с сохранением исходной причины (`raise ... from exc`).
"""

from __future__ import annotations


class AgentError(Exception):
    """Базовая техническая ошибка агента."""


class AgentConfigError(AgentError):
    """Некорректная или неполная конфигурация агента (например, не задан API-ключ)."""


class AgentLLMError(AgentError):
    """Ошибка вызова LLM или невалидный ответ LLM."""
