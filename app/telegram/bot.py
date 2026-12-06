"""Инициализация клиента Telethon для чтения каналов и публикации постов."""

from telethon import TelegramClient

from app.config import settings


def create_telegram_client() -> TelegramClient:
    """Создаёт экземпляр клиента Telethon с параметрами из настроек."""
    return TelegramClient(
        settings.TG_SESSION_NAME,
        settings.TG_API_ID,
        settings.TG_API_HASH,
    )
