"""Асинхронный HTTP-клиент Backend бота (httpx). Секреты не логируются."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import AdminSettings

log = logging.getLogger(__name__)


class BotBackendError(RuntimeError):
    """Ошибка обращения к Backend бота: сеть, таймаут или HTTP-ошибка."""

    def __init__(self, message: str, *, status_code: int | None = None, upstream_status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.upstream_status = upstream_status


class BotBackendClient:
    def __init__(self, settings: AdminSettings) -> None:
        self._settings = settings
        headers: dict[str, str] = {"Accept": "application/json"}
        if settings.bot_api_key:
            headers["X-API-Key"] = settings.bot_api_key
        self._client = httpx.AsyncClient(
            base_url=settings.bot_backend_url,
            timeout=settings.request_timeout_seconds,
            headers=headers,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def base_url(self) -> str:
        return self._settings.bot_backend_url

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        timeout: float | None = None,
    ) -> Any:
        try:
            response = await self._client.request(
                method, path, params=params, json=json, timeout=timeout
            )
        except httpx.TimeoutException as exc:
            raise BotBackendError(
                f"Backend бота не ответил за отведённое время ({self._settings.bot_backend_url})."
            ) from exc
        except httpx.HTTPError as exc:
            raise BotBackendError(
                f"Не удалось подключиться к Backend бота по адресу {self._settings.bot_backend_url}. "
                "Проверьте адрес и доступность сервиса."
            ) from exc

        if response.status_code >= 400:
            detail = _error_detail(response)
            if response.status_code in (401, 403):
                raise BotBackendError(
                    "Backend бота отклонил API Key администратора. Проверьте BOT_BACKEND_API_KEY "
                    "в настройках Backend админ-панели и ADMIN_API_KEY у Backend бота.",
                    status_code=502,
                    upstream_status=response.status_code,
                )
            if 400 <= response.status_code < 500:
                raise BotBackendError(detail or f"Ошибка запроса ({response.status_code})", status_code=response.status_code, upstream_status=response.status_code)
            log.error("Backend бота вернул HTTP %s на %s %s: %s", response.status_code, method, path, detail)
            raise BotBackendError(
                detail or f"Backend бота вернул ошибку {response.status_code}.",
                status_code=502,
                upstream_status=response.status_code,
            )
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise BotBackendError("Backend бота вернул некорректный ответ (не JSON).", status_code=502) from exc


def _error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return (response.text or "").strip()[:300]
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str):
            return detail
        if isinstance(detail, list) and detail:
            first = detail[0]
            if isinstance(first, dict) and first.get("msg"):
                return str(first["msg"])
    return ""
