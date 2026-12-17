"""Настройки Backend админ-панели. Адрес и ключи — только из `.env`/окружения."""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Admin_panel/backend/app/config.py → Admin_panel/
ADMIN_PANEL_ROOT = Path(__file__).resolve().parents[2]


class AdminSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(ADMIN_PANEL_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # Адрес Backend бота и его административный ключ (BOT_BACKEND_API_KEY = ADMIN_API_KEY бота)
    bot_backend_url: str = "http://localhost:8000"
    bot_backend_api_key: SecretStr | None = None
    # Таймауты обращений к Backend бота, сек
    request_timeout_seconds: float = 15.0
    health_timeout_seconds: float = 10.0
    # Разрешённые Origin для CORS (Vite dev-сервер, nginx)
    allowed_origins: str = "http://localhost:5173,http://localhost:8081"
    log_level: str = "INFO"

    @field_validator("bot_backend_url")
    @classmethod
    def _strip_url(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @property
    def bot_api_key(self) -> str | None:
        return _secret(self.bot_backend_api_key)

    @property
    def origins(self) -> list[str]:
        return [item.strip() for item in self.allowed_origins.split(",") if item.strip()]


def _secret(value: SecretStr | None) -> str | None:
    if value is None:
        return None
    text = value.get_secret_value().strip()
    return text or None
