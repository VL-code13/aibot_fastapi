"""Конфигурация приложения на базе pydantic-settings."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Основные настройки подключения к БД, брокеру задач, OpenAI и Telegram."""

    ALLOWED_LANGUAGES: list[str] = ["ru", "en"]

    # База данных и брокер
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/aibot"
    REDIS_URL: str = "redis://localhost:6379/0"

    # OpenAI
    OPENAI_API_KEY: str = "sk-placeholder"
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_TEMPERATURE: float = 0.7
    OPENAI_MAX_TOKENS: int = 600

    # Telegram (Telethon)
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
