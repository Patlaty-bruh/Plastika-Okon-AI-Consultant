"""HTTP-клиент RAG-агента (внутренняя Docker-сеть, по имени сервиса `agent`)."""

from __future__ import annotations

import logging

import httpx
from pydantic import ValidationError

from agent.schemas import AgentResult, Message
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

    async def process(self, message: str, history: list[Message], state: dict | None) -> AgentResult:
        """Отправить сообщение с историей и state, вернуть провалидированный ответ агента."""
        payload = {
            "message": message,
            "history": [m.model_dump() for m in history],
            "state": state or None,
        }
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

    async def health(self) -> bool:
        try:
            response = await self._client.get("/health")
        except httpx.HTTPError:
            return False
        return response.status_code == 200
