"""Клиент LLM (DeepSeek, OpenAI-совместимый API).

`LLMClient` — минимальный протокол, чтобы агент не зависел от конкретной реализации LLM
(в тестах подставляется детерминированная заглушка).
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from typing import Protocol

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from agent import metrics, tracing
from agent.config import AgentSettings
from agent.errors import AgentLLMError

log = logging.getLogger(__name__)


class LLMClient(Protocol):
    """Интерфейс LLM: обычный ответ, JSON-ответ и потоковый JSON-ответ."""

    async def complete(self, system: str, user: str) -> str: ...

    async def complete_json(self, system: str, user: str) -> str: ...

    def stream_json(self, system: str, user: str) -> AsyncIterator[str]: ...


class DeepSeekLLM:
    """LLM DeepSeek через `ChatOpenAI` (base_url = https://api.deepseek.com/v1)."""

    def __init__(self, settings: AgentSettings) -> None:
        self._model_name = settings.llm_model
        self._max_tokens_analyzer = settings.llm_max_tokens_analyzer
        self._max_tokens_answer = settings.llm_max_tokens_answer
        self._max_tokens_smalltalk = settings.llm_max_tokens_smalltalk
        self._client = ChatOpenAI(
            model=settings.llm_model,
            base_url=settings.llm_base_url,
            api_key=settings.api_key,  # AgentConfigError, если ключ не задан
            temperature=settings.llm_temperature,
            timeout=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
        )

    async def complete(self, system: str, user: str) -> str:
        return await self._invoke(system, user, json_mode=False)

    async def complete_json(self, system: str, user: str) -> str:
        return await self._invoke(system, user, json_mode=True)

    async def stream_json(self, system: str, user: str) -> AsyncIterator[str]:
        """Потоковый вызов LLM в JSON-режиме: отдаёт куски текста по мере генерации."""
        messages = [SystemMessage(content=system), HumanMessage(content=user)]
        bind_kwargs: dict[str, object] = {"response_format": {"type": "json_object"}}
        if self._max_tokens_answer > 0:
            bind_kwargs["max_tokens"] = self._max_tokens_answer
        client = self._client.bind(**bind_kwargs)
        parent = tracing.current_span_name()
        span_name = f"{parent}.llm" if parent else "llm"
        with tracing.span(
            span_name,
            type="llm",
            input={"system": system, "user": user, "json_mode": True, "stream": True},
            metadata={"model": self._model_name, "json_mode": True, "stream": True},
            model=self._model_name,
        ) as node:
            started = time.perf_counter()
            parts: list[str] = []
            usage: dict[str, int] | None = None
            try:
                async for chunk in client.astream(messages):
                    chunk_usage = _usage_dict(chunk)
                    if chunk_usage:
                        usage = chunk_usage
                    piece = _extract_text(getattr(chunk, "content", ""))
                    if piece:
                        parts.append(piece)
                        yield piece
            except AgentLLMError:
                raise
            except Exception as exc:  # noqa: BLE001 — любая ошибка транспорта = AgentLLMError
                log.exception("Ошибка потокового вызова LLM %s", self._model_name)
                raise AgentLLMError(f"Ошибка вызова LLM {self._model_name}: {exc}") from exc
            duration = time.perf_counter() - started
            text = "".join(parts)
            if not text.strip():
                raise AgentLLMError(f"LLM {self._model_name} вернула пустой ответ")
            metrics.record_llm_call(duration, usage)
            node.update(output={"response": text, "stream": True}, usage=usage)

    async def _invoke(self, system: str, user: str, *, json_mode: bool) -> str:
        messages = [SystemMessage(content=system), HumanMessage(content=user)]
        bind_kwargs: dict[str, object] = {}
        if json_mode:
            bind_kwargs["response_format"] = {"type": "json_object"}
        max_tokens = self._max_tokens_analyzer if json_mode else self._max_tokens_smalltalk
        if max_tokens > 0:
            bind_kwargs["max_tokens"] = max_tokens
        client = self._client.bind(**bind_kwargs) if bind_kwargs else self._client
        parent = tracing.current_span_name()
        span_name = f"{parent}.llm" if parent else "llm"
        with tracing.span(
            span_name,
            type="llm",
            input={"system": system, "user": user, "json_mode": json_mode},
            metadata={"model": self._model_name, "json_mode": json_mode},
            model=self._model_name,
        ) as node:
            started = time.perf_counter()
            try:
                response = await client.ainvoke(messages)
            except Exception as exc:  # noqa: BLE001 — любая ошибка транспорта = AgentLLMError
                log.exception("Ошибка вызова LLM %s", self._model_name)
                raise AgentLLMError(f"Ошибка вызова LLM {self._model_name}: {exc}") from exc
            duration = time.perf_counter() - started

            text = _extract_text(response.content).strip()
            if not text:
                raise AgentLLMError(f"LLM {self._model_name} вернула пустой ответ")
            usage = _usage_dict(response)
            metrics.record_llm_call(duration, usage)
            node.update(output={"response": text}, usage=usage)
            return text


def _usage_dict(response: object) -> dict[str, int] | None:
    """Токены вызова LLM из ответа LangChain (`usage_metadata`) в формате Opik."""
    return _usage_from_meta(getattr(response, "usage_metadata", None))


def _usage_from_meta(usage: object) -> dict[str, int] | None:
    if not isinstance(usage, dict):
        return None
    result: dict[str, int] = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        value = usage.get(key)
        if isinstance(value, int):
            result[key] = value
    return result or None


def _extract_text(content: object) -> str:
    """Текст ответа LLM из строки или списка частей (`[{"type": "text", "text": ...}]`)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    if isinstance(content, dict):
        text = content.get("text") or content.get("content")
        return text if isinstance(text, str) else ""
    return ""
