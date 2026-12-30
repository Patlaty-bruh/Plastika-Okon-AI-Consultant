"""Настройки RAG-базы знаний. Читаются из .env в корне проекта."""

from __future__ import annotations

from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
QUERY_INSTRUCTION = (
    "Instruct: Given a question about working in 1C:ERP documentation, "
    "retrieve the passages that answer the question.\nQuery: "
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # Поддерживаются оба имени переменных: DB_* (docker-compose) и POSTGRES_* (локальный .env)
    postgres_host: str = Field("localhost", validation_alias=AliasChoices("DB_HOST", "POSTGRES_HOST"))
    postgres_port: int = Field(5435, validation_alias=AliasChoices("DB_PORT", "POSTGRES_PORT"))
    postgres_db: str = Field("consultant_rag", validation_alias=AliasChoices("DB_NAME", "POSTGRES_DB"))
    postgres_user: str = Field("consultant", validation_alias=AliasChoices("DB_USER", "POSTGRES_USER"))
    postgres_password: str = Field("consultant", validation_alias=AliasChoices("DB_PASSWORD", "POSTGRES_PASSWORD"))
    # Таймауты БД: подключение (сек) и выполнение одного запроса (мс).
    postgres_connect_timeout: int = Field(
        5, validation_alias=AliasChoices("DB_CONNECT_TIMEOUT", "POSTGRES_CONNECT_TIMEOUT")
    )
    postgres_statement_timeout_ms: int = Field(
        10000, validation_alias=AliasChoices("DB_STATEMENT_TIMEOUT_MS", "POSTGRES_STATEMENT_TIMEOUT_MS")
    )
    # Пул соединений PostgreSQL (общий на процесс агента).
    db_pool_min_size: int = 1
    db_pool_max_size: int = 10
    db_wait_seconds: float = 60.0

    # Кэш списка процессов в памяти процесса (сек); 0 — без кэша.
    catalog_ttl_seconds: float = 300.0

    embedding_model: str = "Qwen/Qwen3-Embedding-0.6B"
    embedding_dim: int = 1024
    embedding_device: str | None = None
    embedding_dtype: str = "float32"
    embedding_batch_size: int = 8
    # Максимум одновременных вызовов model.encode (защита модели от параллельных вызовов).
    embedding_max_concurrency: int = 1
    query_instruction: str = QUERY_INSTRUCTION
    # Небольшой LRU-кэш embeddings запросов: один и тот же текст (FAQ → fallback в Agent)
    # не эмбеддится повторно; 0 — кэш выключен.
    embedding_query_cache_size: int = 256

    chunk_merge_threshold: float = 0.35
    chunk_max_chars: int = 1200

    # Порог косинусной близости для retrieval: результаты ниже считаются нерелевантными.
    search_min_similarity: float = 0.45

    # Гибридный поиск: к векторной выдаче добавляется полнотекстовый поиск по ключевым словам.
    search_hybrid_enabled: bool = True
    # Вес ключевого поиска в итоговой релевантности: лучший ключевой результат получает этот балл.
    search_lexical_weight: float = 0.85

    # FAQ-маршрутизация до основного RAG-агента. Порог и запас неоднозначности
    # настраиваются по результатам тестирования на реальных вопросах.
    faq_enabled: bool = True
    faq_min_similarity: float = 0.65
    faq_ambiguity_margin: float = 0.03
    faq_search_limit: int = 5

    # Валидатор сообщений (мусор не должен доходить до embeddings/LLM).
    message_max_chars: int = 2000
    message_max_repeat_run: int = 8

    # Ключ внутреннего HTTP API агента (X-API-Key). Читается из AGENT_ADMIN_API_KEY.
    admin_api_key: SecretStr | None = Field(
        None, validation_alias=AliasChoices("AGENT_ADMIN_API_KEY")
    )

    @property
    def admin_api_key_value(self) -> str | None:
        if self.admin_api_key is None:
            return None
        value = self.admin_api_key.get_secret_value().strip()
        return value or None

    log_level: str = "INFO"

    docs_dir: Path = PROJECT_ROOT / "Документация для консультанта"
    images_dir: Path = PROJECT_ROOT / "data" / "images"
    migrations_dir: Path = PROJECT_ROOT / "migrations"
    log_file: Path = PROJECT_ROOT / "logs" / "rag.log"

    @property
    def conninfo_kwargs(self) -> dict[str, object]:
        return {
            "host": self.postgres_host,
            "port": self.postgres_port,
            "dbname": self.postgres_db,
            "user": self.postgres_user,
            "password": self.postgres_password,
            "connect_timeout": self.postgres_connect_timeout,
            "options": f"-c statement_timeout={self.postgres_statement_timeout_ms}",
        }
