"""Слой конфигурации (pydantic-settings): сборка адресов подключения и валидация при старте."""

import json

from pydantic import Field, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Единый контракт настроек приложения (паттерн Single Source of Truth)."""

    # --- 1. Параметры PostgreSQL ---
    POSTGRES_USER: str = "aibot"
    POSTGRES_PASSWORD: str = "aibot"
    POSTGRES_DB: str = "aibot"
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    CUSTOM_DATABASE_URL: str | None = None

    # --- 2. Параметры RabbitMQ (Broker) ---
    RABBITMQ_USER: str = "aibot"
    RABBITMQ_PASSWORD: str = "aibot"
    RABBITMQ_HOST: str = "localhost"
    RABBITMQ_PORT: int = 5672
    RABBITMQ_VHOST: str = "aibot"

    # --- 3. Параметры Redis (Result Backend) ---
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0

    # --- 4. Параметры OpenAI API ---
    OPENAI_API_KEY: str = "sk-placeholder"
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_TEMPERATURE: float = Field(default=0.7, ge=0.0, le=2.0)
    OPENAI_MAX_TOKENS: int = Field(default=600, ge=50, le=4096)
    AI_SYSTEM_PROMPT: str = (
        "Ты — опытный редактор технологического Telegram-канала. "
        "Сделай краткое, интересное описание новости для Telegram-канала, "
        "добавь уместные emoji и вовлекающий призыв к действию (call to action) в конце. "
        "Пиши живым, лаконичным языком без воды, структурируй текст абзацами."
    )

    # --- 5. Параметры Telegram (Telethon) ---
    TG_API_ID: int = 123456
    TG_API_HASH: str = "placeholder_hash"
    TG_SESSION_NAME: str = "aibot_session"
    TG_TARGET_CHANNEL: str = "@your_target_channel"

    # --- 6. Параметры парсинга, фильтрации и расписания ---
    LOG_LEVEL: str = "INFO"
    PARSE_LIMIT: int = Field(default=20, ge=1, le=100)
    PARSE_SINCE_HOURS: int = Field(default=24, ge=1, le=168)
    HTTP_TIMEOUT: float = Field(default=15.0, ge=1.0, le=60.0)
    DEDUP_TTL_DAYS: int = Field(default=7, ge=1, le=365)
    ALLOWED_LANGUAGES: list[str] = ["ru", "en"]
    COLLECT_INTERVAL_MINUTES: int = Field(default=30, ge=1, le=1440)

    @field_validator("CUSTOM_DATABASE_URL")
    @classmethod
    def validate_custom_db_url(cls, v: str | None) -> str | None:
        """Fail-fast проверка: разрешаем только асинхронные драйверы (asyncpg или aiosqlite)."""
        if v is not None and not v.startswith(("postgresql+asyncpg://", "sqlite+aiosqlite://")):
            raise ValueError(
                "CUSTOM_DATABASE_URL должна начинаться с 'postgresql+asyncpg://' "
                "или 'sqlite+aiosqlite://'"
            )
        return v

    @field_validator("ALLOWED_LANGUAGES", mode="before")
    @classmethod
    def parse_allowed_languages(cls, v: str | list[str]) -> list[str]:
        """Поддерживает форматы ALLOWED_LANGUAGES=ru,en и ALLOWED_LANGUAGES=["ru","en"]."""
        if isinstance(v, str):
            raw = v.strip()
            if not raw:
                return []
            if raw.startswith("["):
                parsed = json.loads(raw)
                return [str(lang).strip().lower() for lang in parsed if str(lang).strip()]
            return [lang.strip().lower() for lang in raw.split(",") if lang.strip()]
        return v

    @property
    def DEBUG(self) -> bool:
        """Вычисляет булев флаг отладки из LOG_LEVEL для совместимости с setup_logging()."""
        return self.LOG_LEVEL.strip().upper() == "DEBUG"

    @computed_field
    @property
    def DATABASE_URL(self) -> str:
        """Возвращает строку подключения к БД для SQLAlchemy (asyncpg по умолчанию)."""
        if self.CUSTOM_DATABASE_URL:
            return self.CUSTOM_DATABASE_URL
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    @computed_field
    @property
    def CELERY_BROKER_URL(self) -> str:
        """Возвращает AMQP-адрес брокера RabbitMQ для отправки и получения задач."""
        return (
            f"amqp://{self.RABBITMQ_USER}:{self.RABBITMQ_PASSWORD}"
            f"@{self.RABBITMQ_HOST}:{self.RABBITMQ_PORT}/{self.RABBITMQ_VHOST}"
        )

    @computed_field
    @property
    def REDIS_URL(self) -> str:
        """Возвращает адрес Redis для хранения промежуточных результатов цепочек Celery."""
        return f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
        enable_decoding=False,
    )


settings = Settings()
