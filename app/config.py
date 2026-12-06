"""Модуль конфигурации приложения на базе pydantic-settings.

Считывает и валидирует переменные окружения из файла `.env`
для подключения к PostgreSQL, Redis, OpenAI API и Telegram API.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Основные настройки сервиса AI-генератора постов."""

    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/aibot"
    REDIS_URL: str = "redis://localhost:6379/0"

    OPENAI_API_KEY: str = "sk-placeholder"
    OPENAI_MODEL: str = "gpt-4o-mini"

    TG_API_ID: int = 123456
    TG_API_HASH: str = "placeholder_hash"
    TG_SESSION_NAME: str = "aibot_session"
    TG_TARGET_CHANNEL: str = "@your_target_channel"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
