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
    # Секретный токен заголовка X-Telegram-Bot-Api-Secret-Token для POST /webhook
    telegram_webhook_secret: SecretStr | None = None
    # chat_id разрешённых пользователей: один или несколько через запятую/пробел
    allowed_chat_id: str = ""
    telegram_api_base: str = "https://api.telegram.org"
    telegram_timeout_seconds: float = 60.0
    # Long Polling: получать обновления самостоятельно (webhook не используется)
    telegram_polling_enabled: bool = True
    telegram_poll_timeout_seconds: int = 25
    telegram_poll_retry_seconds: float = 3.0
    # Streaming: черновики sendMessageDraft в приватных чатах + финальное сообщение
    telegram_stream_enabled: bool = True
    telegram_draft_interval_seconds: float = 1.2
    # Сколько живёт предложение выбрать тему (сек)
    clarification_ttl_seconds: int = 3600

    # --- RAG-агент (внутри Docker-сети — по имени сервиса) ---
    agent_url: str = "http://agent:8000"
    # Время ожидания ответа агента по HTTP, сек (AGENT_TIMEOUT_SECONDS); должно быть больше
    # бюджета агента на сообщение (AGENT_MESSAGE_TIMEOUT_SECONDS), чтобы дождаться его ответа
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

    # --- Очередь сообщений и диспетчер ---
    queue_maxsize: int = 100
    history_limit: int = 20
    # Максимум чатов, обрабатываемых одновременно (в каждом чате сообщения строго по очереди)
    max_concurrent_chats: int = 4
    # In-memory дедупликация update_id (ограниченный размер + TTL)
    update_dedup_maxsize: int = 10000
    update_dedup_ttl_seconds: float = 3600.0
    # Сколько ждать завершения активных обработчиков при остановке
    shutdown_grace_seconds: float = 10.0
    # Пул соединений PostgreSQL (один на процесс Backend)
    db_pool_min_size: int = 1
    db_pool_max_size: int = 10

    # --- Административный API (его использует Backend админ-панели) ---
    # Ключ передаётся в заголовке X-API-Key; пусто — админ-API выключен
    admin_api_key: SecretStr | None = None
    admin_timezone: str = "Europe/Moscow"
    # Тарифы DeepSeek для оценки стоимости LLM (USD за 1 млн токенов)
    llm_price_input_per_m: float = 0.27
    llm_price_output_per_m: float = 1.10
    # Ключ к внутреннему API RAG-агента (тот же AGENT_ADMIN_API_KEY, что у агента)
    agent_api_key: SecretStr | None = Field(
        None, validation_alias=AliasChoices("AGENT_ADMIN_API_KEY")
    )
    # Opik: статус сервиса и ссылка на трассировку
    opik_api_key: SecretStr | None = None
    opik_project_name: str = "consultant-rag"
    opik_api_url: str = "https://www.comet.com/opik/api"
    opik_workspace: str = "default"
    opik_ui_url_template: str = "https://www.comet.com/opik/projects/{project}/traces/{trace_id}"

    log_level: str = "INFO"

    @property
    def agent_api_key_value(self) -> str | None:
        if self.agent_api_key is None:
            return None
        value = self.agent_api_key.get_secret_value().strip()
        return value or None

    @property
    def opik_key_value(self) -> str | None:
        if self.opik_api_key is None:
            return None
        value = self.opik_api_key.get_secret_value().strip()
        return value or None

    @property
    def admin_key(self) -> str | None:
        if self.admin_api_key is None:
            return None
        value = self.admin_api_key.get_secret_value().strip()
        return value or None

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
