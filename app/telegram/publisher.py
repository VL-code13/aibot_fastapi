"""Сервис публикации сгенерированных постов в Telegram-канал (Bot API / Telethon / Dry Run)."""

import logging
from datetime import UTC, datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import TelegramClient
from telethon.errors import RPCError

from app.config import settings
from app.models import Post, PostStatus
from app.telegram.bot import create_telegram_client

logger = logging.getLogger(__name__)


async def _send_via_bot_api(token: str, channel: str, text: str) -> None:
    """Отправляет сообщение в канал через стандартный HTTPS Telegram Bot API."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    # Используем асинхронный клиент httpx с таймаутом из настроек, чтобы не блокировать event loop.
    async with httpx.AsyncClient(timeout=settings.HTTP_TIMEOUT) as http_client:
        response = await http_client.post(
            url,
            json={
                "chat_id": channel,
                "text": text,
                # Отключаем предпросмотр ссылок, чтобы карточка сайта не перекрывала текст поста.
                "disable_web_page_preview": True,
            },
        )
        # Если Telegram вернул HTTP 4xx/5xx (неверный токен, бот не админ канала), выбросит ошибку.
        response.raise_for_status()


async def _send_via_telethon(
    channel: str,
    text: str,
    client: TelegramClient | None = None,
) -> None:
    """Отправляет сообщение в канал через пользовательский MTProto-клиент Telethon."""
    # Поддержка Dependency Injection: если client передан извне (в тестах), не закрываем его здесь.
    owns_client = client is None
    tg_client = client or create_telegram_client()

    try:
        if owns_client:
            await tg_client.connect()
        await tg_client.send_message(channel, text)
    finally:
        if owns_client and tg_client.is_connected():
            await tg_client.disconnect()


async def publish_post_to_telegram(
    db: AsyncSession,
    post: Post,
    client: TelegramClient | None = None,
    target_channel: str | None = None,
) -> Post:
    """Отправляет пост в канал и переводит его в статус PUBLISHED или FAILED."""
    # 1. Идемпотентность: защита от дублей в канале при повторной доставке задачи брокером.
    if post.status == PostStatus.PUBLISHED:
        return post

    # 2. Валидация до обращения к сети: пустой текст сразу переводим в FAILED.
    if not post.generated_text or not post.generated_text.strip():
        post.status = PostStatus.FAILED
        post.error_message = "Пустой текст поста: публикация невозможна"
        await db.commit()
        await db.refresh(post)
        return post

    channel = target_channel or settings.TG_TARGET_CHANNEL

    try:
        # 3. Выбор стратегии отправки: Dry Run -> Bot API (@BotFather) -> Telethon.
        # Если в тестах явно передан мок client, используем ветку Telethon независимо от токена.
        if settings.TELEGRAM_DRY_RUN:
            logger.info("[DRY RUN] Пост post_id=%s подготовлен для %s", post.id, channel)
        elif settings.TG_BOT_TOKEN and client is None:
            await _send_via_bot_api(settings.TG_BOT_TOKEN, channel, post.generated_text)
        else:
            await _send_via_telethon(channel, post.generated_text, client=client)

        post.status = PostStatus.PUBLISHED
        post.published_at = datetime.now(UTC)
        post.error_message = None
    except (RPCError, httpx.HTTPError, OSError, ValueError) as exc:
        # Любую сетевую ошибку или отказ Telegram API сохраняем в БД
        # для мониторинга (/api/posts/errors).
        logger.error("Ошибка публикации post_id=%s в Telegram: %s", post.id, exc)
        post.status = PostStatus.FAILED
        post.error_message = f"Telegram publish error: {exc}"

    # 4. Фиксируем итоговое состояние конечного автомата (PUBLISHED или FAILED) в базе данных.
    await db.commit()
    await db.refresh(post)
    return post
