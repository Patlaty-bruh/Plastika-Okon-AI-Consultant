"""Настройки Backend-сервиса (Telegram-шлюз) — из окружения и корневого `.env`."""

from __future__ import annotations

from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class BackendSettings(BaseSettings):
    """Конфигурация backend'а. Секреты не логируются и в образ не копируются."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # --- Telegram ---
    telegram_bot_token: SecretStr | None = None
    telegram_webhook_secret: SecretStr | None = None
    # chat_id разрешённых пользователей: один или несколько через запятую/пробел
    allowed_chat_id: str = ""
    telegram_api_base: str = "https://api.telegram.org"
    telegram_timeout_seconds: float = 60.0

    # --- RAG-агент (внутри Docker-сети — по имени сервиса) ---
    agent_url: str = "http://agent:8000"
    agent_timeout_seconds: float = 90.0

    # --- База данных (общая с базой знаний; те же DB_*/POSTGRES_* переменные) ---
    db_host: str = Field("database", validation_alias=AliasChoices("DB_HOST", "POSTGRES_HOST"))
    db_port: int = Field(5432, validation_alias=AliasChoices("DB_PORT", "POSTGRES_PORT"))
    db_name: str = Field("consultant_rag", validation_alias=AliasChoices("DB_NAME", "POSTGRES_DB"))
    db_user: str = Field("consultant", validation_alias=AliasChoices("DB_USER", "POSTGRES_USER"))
    db_password: str = Field("consultant", validation_alias=AliasChoices("DB_PASSWORD", "POSTGRES_PASSWORD"))
    db_connect_timeout: int = 5
    db_wait_seconds: float = 60.0

    # --- Разрешённые каталоги базы знаний для вложений ---
    knowledge_base_path: Path = Field(
        PROJECT_ROOT / "Документация для консультанта",
        validation_alias=AliasChoices("KNOWLEDGE_BASE_PATH", "DOCS_DIR"),
    )
    images_path: Path = Field(
        PROJECT_ROOT / "data" / "images",
        validation_alias=AliasChoices("IMAGES_PATH", "IMAGES_DIR"),
    )

    # --- Очередь сообщений ---
    queue_maxsize: int = 100
    history_limit: int = 20

    log_level: str = "INFO"

    @property
    def bot_token(self) -> str:
        if self.telegram_bot_token is None or not self.telegram_bot_token.get_secret_value():
            raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN в .env")
        return self.telegram_bot_token.get_secret_value()

    @property
    def webhook_secret(self) -> str | None:
        if self.telegram_webhook_secret is None:
            return None
        value = self.telegram_webhook_secret.get_secret_value().strip()
        return value or None

    @property
    def allowed_chat_ids(self) -> set[int]:
        """Разрешённые chat_id из ALLOWED_CHAT_ID (через запятую/пробел)."""
        result: set[int] = set()
        for part in self.allowed_chat_id.replace(",", " ").split():
            try:
                result.add(int(part))
            except ValueError:
                continue
        return result

    @property
    def db_conninfo(self) -> dict[str, object]:
        return {
            "host": self.db_host,
            "port": self.db_port,
            "dbname": self.db_name,
            "user": self.db_user,
            "password": self.db_password,
            "connect_timeout": self.db_connect_timeout,
        }

    def attachment_roots(self) -> list[Path]:
        return [self.knowledge_base_path.resolve(), self.images_path.resolve()]
