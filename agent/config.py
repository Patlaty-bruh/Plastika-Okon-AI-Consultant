"""Настройки LLM-агента (DeepSeek через OpenAI-совместимый API).

API-ключ берётся из существующего `.env` (переменная `DEEPSEEK_API`) и хранится как `SecretStr`:
он не попадает ни в логи, ни в repr настроек.
"""

from __future__ import annotations

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from agent.errors import AgentConfigError
from rag1c.config import PROJECT_ROOT


class AgentSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # ключ DeepSeek из .env (переменная DEEPSEEK_API или DEEPSEEK_API_KEY)
    deepseek_api: SecretStr | None = Field(
        None, validation_alias=AliasChoices("DEEPSEEK_API", "DEEPSEEK_API_KEY")
    )

    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_model: str = "deepseek-chat"
    llm_temperature: float = 0.0
    # Таймаут одного HTTP-запроса к LLM и число повторов при ошибке
    llm_timeout_seconds: float = 30.0
    llm_max_retries: int = 1
    # Общий лимит времени агента на обработку одного сообщения, сек (AGENT_MESSAGE_TIMEOUT_SECONDS)
    message_timeout_seconds: float = Field(60.0, validation_alias="AGENT_MESSAGE_TIMEOUT_SECONDS")
    # Максимум одновременных вызовов LLM: отдельно для анализатора (LLM №1)
    # и для генерации ответа/smalltalk (LLM №2).
    llm_analyzer_max_concurrency: int = 4
    llm_answer_max_concurrency: int = 4
    # Ключ к HTTP API агента (X-API-Key, AGENT_ADMIN_API_KEY); пусто — авторизация выключена
    admin_api_key: SecretStr | None = Field(
        None, validation_alias=AliasChoices("AGENT_ADMIN_API_KEY")
    )

    @property
    def admin_api_key_value(self) -> str | None:
        if self.admin_api_key is None:
            return None
        value = self.admin_api_key.get_secret_value().strip()
        return value or None

    # сколько последних сообщений истории учитывать
    history_limit: int = 20
    # Бюджет истории в промптах (экономия токенов и времени LLM): анализатору и ответу
    # передаются только последние сообщения в пределах лимита символов, длинные обрезаются
    history_analyzer_max_messages: int = 6
    history_analyzer_max_chars: int = 3000
    history_answer_max_messages: int = 6
    history_answer_max_chars: int = 4000
    history_message_max_chars: int = 600
    # Лимиты completion-токенов LLM (0 — без ограничения)
    llm_max_tokens_analyzer: int = 500
    llm_max_tokens_answer: int = 1000
    llm_max_tokens_smalltalk: int = 400
    # ограничения на вложения в ответе агента:
    # иллюстрации — у не более чем N самых релевантных шагов (у шага берутся все его картинки)
    max_image_steps_in_answer: int = 3
    # исходные документы — не больше N (и только на вопрос о процессе в целом)
    max_source_files_in_answer: int = 3

    # --- Opik: трассировка узлов агента и вызовов LLM (включается, если задан OPIK_API_KEY) ---
    opik_api_key: SecretStr | None = None
    opik_project_name: str = "consultant-rag"
    opik_enabled: bool = True

    @property
    def opik_api_key_value(self) -> str | None:
        """Ключ Opik в виде строки или None (пустой ключ = трассировка выключена)."""
        if self.opik_api_key is None:
            return None
        value = self.opik_api_key.get_secret_value().strip()
        return value or None

    @property
    def api_key(self) -> str:
        """API-ключ DeepSeek; ошибка конфигурации, если ключ не задан."""
        if self.deepseek_api is None:
            raise AgentConfigError(
                "Не задан API-ключ DeepSeek: добавьте переменную DEEPSEEK_API в .env"
            )
        value = self.deepseek_api.get_secret_value().strip()
        if not value:
            raise AgentConfigError(
                "Пустой API-ключ DeepSeek: проверьте переменную DEEPSEEK_API в .env"
            )
        return value
