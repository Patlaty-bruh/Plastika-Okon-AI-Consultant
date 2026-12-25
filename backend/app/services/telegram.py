"""Клиент Telegram Bot API (httpx, без SDK): getUpdates / sendMessage / sendMessageDraft /
sendPhoto / sendDocument / inline-клавиатуры / callback_query.

URL запросов содержит токен бота — в логи попадают только имена методов и описания ошибок.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx

from backend.app.config import BackendSettings

log = logging.getLogger(__name__)

MESSAGE_LIMIT = 4096
CAPTION_LIMIT = 1024


class TelegramError(RuntimeError):
    """Ошибка Telegram Bot API или сети."""


class TelegramClient:
    def __init__(self, settings: BackendSettings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._timeout = settings.telegram_timeout_seconds
        self._client = httpx.AsyncClient(
            base_url=f"{settings.telegram_api_base.rstrip('/')}/bot{settings.bot_token}",
            timeout=self._timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _call(self, method: str, *, data: dict[str, str] | None = None,
                    files: dict[str, tuple[str, bytes]] | None = None,
                    timeout: float | None = None) -> Any:
        try:
            response = await self._client.post(f"/{method}", data=data, files=files, timeout=timeout)
        except httpx.HTTPError as exc:
            # сообщение исключения httpx может содержать URL с токеном — не пробрасываем его текст
            raise TelegramError(f"Telegram {method}: сеть недоступна ({type(exc).__name__})") from None
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code != 200 or not payload.get("ok", False):
            description = str(payload.get("description") or f"HTTP {response.status_code}")
            raise TelegramError(f"Telegram {method}: {description}")
        return payload.get("result")

    async def send_message(
        self, chat_id: int, text: str, *, reply_markup: dict[str, Any] | None = None
    ) -> int | None:
        data = {"chat_id": str(chat_id), "text": text[:MESSAGE_LIMIT]}
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        result = await self._call("sendMessage", data=data)
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return result["message_id"]
        return None

    async def send_message_draft(self, chat_id: int, draft_id: int, text: str) -> None:
        """Промежуточный черновик (стриминг текста). Поддерживается в приватных чатах."""
        await self._call(
            "sendMessageDraft",
            data={
                "chat_id": str(chat_id),
                "draft_id": str(draft_id),
                "text": text[:MESSAGE_LIMIT],
            },
        )

    async def edit_message_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: dict[str, Any] | None = None
    ) -> None:
        markup = reply_markup if reply_markup is not None else {"inline_keyboard": []}
        await self._call(
            "editMessageReplyMarkup",
            data={
                "chat_id": str(chat_id),
                "message_id": str(message_id),
                "reply_markup": json.dumps(markup, ensure_ascii=False),
            },
        )

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> None:
        data = {"callback_query_id": callback_query_id}
        if text:
            data["text"] = text[:200]
        await self._call("answerCallbackQuery", data=data)

    async def send_photo(self, chat_id: int, file_path: Path, caption: str | None = None) -> None:
        data = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption[:CAPTION_LIMIT]
        payload = file_path.read_bytes()
        await self._call("sendPhoto", data=data, files={"photo": (file_path.name, payload)})

    async def send_document(self, chat_id: int, file_path: Path, caption: str | None = None) -> None:
        data = {"chat_id": str(chat_id)}
        if caption:
            data["caption"] = caption[:CAPTION_LIMIT]
        payload = file_path.read_bytes()
        await self._call("sendDocument", data=data, files={"document": (file_path.name, payload)})

    # --- long polling ---
    async def get_updates(self, offset: int | None, timeout: int) -> list[dict[str, Any]]:
        """getUpdates: long polling с подтверждением через offset (update_id + 1)."""
        data = {
            "timeout": str(timeout),
            "allowed_updates": json.dumps(["message", "callback_query"]),
        }
        if offset is not None:
            data["offset"] = str(offset)
        # ждём ответ дольше, чем длится сам long polling
        request_timeout = max(self._timeout, timeout + 15.0)
        result = await self._call("getUpdates", data=data, timeout=request_timeout)
        return result if isinstance(result, list) else []

    # --- служебные методы (CLI) ---
    async def set_webhook(
        self, url: str, secret_token: str, *, drop_pending_updates: bool = False
    ) -> bool:
        """Зарегистрировать webhook с секретным заголовком; токен бота и секрет не логируются."""
        result = await self._call(
            "setWebhook",
            data={
                "url": url,
                "secret_token": secret_token,
                "drop_pending_updates": "true" if drop_pending_updates else "false",
            },
        )
        return bool(result)

    async def get_me(self) -> dict[str, Any]:
        return await self._call("getMe") or {}

    async def delete_webhook(self) -> dict[str, Any]:
        return await self._call("deleteWebhook") or {}

    async def get_webhook_info(self) -> dict[str, Any]:
        return await self._call("getWebhookInfo") or {}
