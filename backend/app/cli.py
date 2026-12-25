"""CLI Backend-сервиса: диагностика Telegram и отправка тестового сообщения.

Примеры (в контейнере):
    docker compose run --rm backend python -m backend.app.cli get-me
    docker compose run --rm backend python -m backend.app.cli webhook-info
    docker compose run --rm backend python -m backend.app.cli set-webhook https://example.ngrok-free.dev/webhook
    docker compose run --rm backend python -m backend.app.cli delete-webhook
    docker compose run --rm backend python -m backend.app.cli send-test 123456789 "проверка"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from backend.app.config import BackendSettings
from backend.app.services.telegram import TelegramClient, TelegramError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="backend.app.cli", description="Telegram CLI для backend'а")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("get-me", help="проверить токен бота (getMe)")
    sub.add_parser("delete-webhook", help="удалить webhook (нужно для Long Polling)")
    sub.add_parser("webhook-info", help="показать getWebhookInfo")
    set_webhook = sub.add_parser(
        "set-webhook", help="зарегистрировать webhook (URL + TELEGRAM_WEBHOOK_SECRET)"
    )
    set_webhook.add_argument("url", help="публичный HTTPS-адрес webhook, например https://<ngrok>/webhook")
    send_test = sub.add_parser("send-test", help="отправить тестовое текстовое сообщение")
    send_test.add_argument("chat_id", type=int)
    send_test.add_argument("text")
    return parser


async def run(args: argparse.Namespace, settings: BackendSettings) -> int:
    if args.command == "set-webhook":
        if not settings.webhook_secret:
            print("Ошибка конфигурации: не задан TELEGRAM_WEBHOOK_SECRET", file=sys.stderr)
            return 1
        if settings.telegram_bot_token is None or not settings.telegram_bot_token.get_secret_value().strip():
            print("Ошибка конфигурации: не задан TELEGRAM_BOT_TOKEN", file=sys.stderr)
            return 1
        url = (args.url or "").strip()
        if not url.lower().startswith("https://"):
            print("Ошибка: URL webhook должен начинаться с https://", file=sys.stderr)
            return 1
        args.url = url

    telegram = TelegramClient(settings)
    try:
        if args.command == "set-webhook":
            result = await telegram.set_webhook(
                args.url, settings.webhook_secret or "", drop_pending_updates=False
            )
            if result is not True:
                print("Telegram API не подтвердил регистрацию webhook", file=sys.stderr)
                return 1
            print(f"Webhook зарегистрирован: {args.url}")
            result = {"ok": True, "result": True}
        elif args.command == "get-me":
            result: Any = await telegram.get_me()
        elif args.command == "delete-webhook":
            result = await telegram.delete_webhook()
        elif args.command == "webhook-info":
            result = await telegram.get_webhook_info()
        else:  # send-test
            await telegram.send_message(args.chat_id, args.text)
            result = {"sent": True}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except TelegramError as exc:
        print(f"Ошибка Telegram: {exc}", file=sys.stderr)
        return 1
    finally:
        await telegram.aclose()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(run(args, BackendSettings()))


if __name__ == "__main__":
    raise SystemExit(main())
