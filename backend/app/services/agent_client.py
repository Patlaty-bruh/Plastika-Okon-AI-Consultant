"""HTTP-клиент RAG-агента (внутренняя Docker-сеть, по имени сервиса `agent`)."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
from pydantic import ValidationError

from agent.schemas import (
    AgentResult,
    ClarificationContext,
    FaqPage,
    Message,
    SelectedStep,
    SelectedTopic,
)
from backend.app.config import BackendSettings

log = logging.getLogger(__name__)


class AgentClientError(RuntimeError):
    """Агент недоступен или вернул некорректный ответ."""


class AgentClient:
    def __init__(self, settings: BackendSettings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(
            base_url=settings.agent_url.rstrip("/"),
            timeout=settings.agent_timeout_seconds,
            transport=transport,
        )
        self._headers: dict[str, str] = {}
        if settings.agent_api_key_value:
            self._headers["X-API-Key"] = settings.agent_api_key_value

    async def aclose(self) -> None:
        await self._client.aclose()

    def _payload(
        self,
        message: str,
        history: list[Message],
        state: dict | None,
        selected_topic: SelectedTopic | dict[str, Any] | None,
        selected_step: SelectedStep | dict[str, Any] | None,
        clarification: ClarificationContext | dict[str, Any] | None,
        request_id: str | None = None,
        faq_id: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "message": message,
            "history": [m.model_dump() for m in history],
            "state": state or None,
        }
        if request_id:
            payload["request_id"] = request_id
        if faq_id is not None:
            payload["faq_id"] = faq_id
        if selected_topic is not None:
            payload["selected_topic"] = (
                selected_topic.model_dump() if isinstance(selected_topic, SelectedTopic) else selected_topic
            )
        if selected_step is not None:
            payload["selected_step"] = (
                selected_step.model_dump() if isinstance(selected_step, SelectedStep) else selected_step
            )
        if clarification is not None:
            payload["clarification"] = (
                clarification.model_dump()
                if isinstance(clarification, ClarificationContext)
                else clarification
            )
        return payload

    async def process(
        self,
        message: str,
        history: list[Message],
        state: dict | None,
        *,
        selected_topic: SelectedTopic | dict[str, Any] | None = None,
        selected_step: SelectedStep | dict[str, Any] | None = None,
        clarification: ClarificationContext | dict[str, Any] | None = None,
        request_id: str | None = None,
        faq_id: int | None = None,
    ) -> AgentResult:
        """Отправить сообщение с историей и state, вернуть провалидированный ответ агента."""
        payload = self._payload(
            message, history, state, selected_topic, selected_step, clarification, request_id, faq_id
        )
        try:
            response = await self._client.post("/process", json=payload, headers=self._headers)
        except httpx.HTTPError as exc:
            raise AgentClientError(f"Агент недоступен: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise AgentClientError(
                f"Агент вернул HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            return AgentResult.model_validate(response.json())
        except ValidationError as exc:
            raise AgentClientError(f"Некорректный ответ агента: {exc}") from exc

    async def process_stream(
        self,
        message: str,
        history: list[Message],
        state: dict | None,
        *,
        selected_topic: SelectedTopic | dict[str, Any] | None = None,
        selected_step: SelectedStep | dict[str, Any] | None = None,
        clarification: ClarificationContext | dict[str, Any] | None = None,
        request_id: str | None = None,
        faq_id: int | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Потоковый вызов агента: события NDJSON (text_start/text_delta/text_end/image/result)."""
        payload = self._payload(
            message, history, state, selected_topic, selected_step, clarification, request_id, faq_id
        )
        try:
            async with self._client.stream(
                "POST", "/process/stream", json=payload, headers=self._headers
            ) as response:
                if response.status_code != 200:
                    body = await response.aread()
                    raise AgentClientError(
                        f"Агент вернул HTTP {response.status_code}: "
                        f"{body.decode('utf-8', errors='replace')[:300]}"
                    )
                async for line in response.aiter_lines():
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        event = json.loads(text)
                    except ValueError as exc:
                        raise AgentClientError("Некорректный поток ответа агента") from exc
                    if not isinstance(event, dict):
                        continue
                    if event.get("type") == "error":
                        raise AgentClientError(str(event.get("message") or "Ошибка агента"))
                    yield event
        except httpx.HTTPError as exc:
            raise AgentClientError(f"Агент недоступен: {type(exc).__name__}") from exc

    async def faq_step(self, step_id: int) -> SelectedStep:
        """Получить метаданные шага для кнопки FAQ (ответ по шагу строит LLM)."""
        try:
            response = await self._client.post(
                "/faq/step",
                json={"step_id": int(step_id)},
                headers=self._headers,
            )
        except httpx.HTTPError as exc:
            raise AgentClientError(f"Агент недоступен: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise AgentClientError(
                f"Агент вернул HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            return SelectedStep.model_validate(response.json())
        except ValidationError as exc:
            raise AgentClientError(f"Некорректный ответ агента: {exc}") from exc

    async def faq_page(
        self,
        process_id: int,
        page: int = 0,
        exclude_step_id: int | None = None,
    ) -> FaqPage:
        """Получить страницу кнопок шагов процесса для готового ответа FAQ."""
        payload: dict[str, Any] = {"process_id": process_id, "page": page}
        if exclude_step_id is not None:
            payload["exclude_step_id"] = int(exclude_step_id)
        try:
            response = await self._client.post(
                "/faq/page",
                json=payload,
                headers=self._headers,
            )
        except httpx.HTTPError as exc:
            raise AgentClientError(f"Агент недоступен: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise AgentClientError(
                f"Агент вернул HTTP {response.status_code}: {response.text[:300]}"
            )
        try:
            return FaqPage.model_validate(response.json())
        except ValidationError as exc:
            raise AgentClientError(f"Некорректный ответ агента: {exc}") from exc

    async def health(self) -> bool:
        try:
            response = await self._client.get("/health")
        except httpx.HTTPError:
            return False
        return response.status_code == 200
