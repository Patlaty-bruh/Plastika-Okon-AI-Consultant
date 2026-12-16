"""Настройки RAG-базы знаний. Читаются из .env в корне проекта."""

from __future__ import annotations

from pathlib import Path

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
    )

    postgres_host: str = "localhost"
    postgres_port: int = 5435
    postgres_db: str = "consultant_rag"
    postgres_user: str = "consultant"
    postgres_password: str = "consultant"
    # Таймауты БД: подключение (сек) и выполнение одного запроса (мс).
    postgres_connect_timeout: int = 5
    postgres_statement_timeout_ms: int = 10000

    # Кэш списка процессов в памяти процесса (сек); 0 — без кэша.
    catalog_ttl_seconds: float = 300.0

    embedding_model: str = "Qwen/Qwen3-Embedding-0.6B"
    embedding_dim: int = 1024
    embedding_device: str | None = None
    embedding_dtype: str = "float32"
    embedding_batch_size: int = 8
    query_instruction: str = QUERY_INSTRUCTION

    chunk_merge_threshold: float = 0.35
    chunk_max_chars: int = 1200

    # Порог косинусной близости для retrieval: результаты ниже считаются нерелевантными.
    search_min_similarity: float = 0.45

    # Гибридный поиск: к векторной выдаче добавляется полнотекстовый поиск по ключевым словам.
    search_hybrid_enabled: bool = True
    # Вес ключевого поиска в итоговой релевантности: лучший ключевой результат получает этот балл.
    search_lexical_weight: float = 0.85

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
