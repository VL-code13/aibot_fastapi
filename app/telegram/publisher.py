"""Модуль публикации сгенерированных постов в целевой Telegram-канал через Telethon."""

import logging
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession
from telethon import TelegramClient
from telethon.errors import RPCError

from app.config import settings
from app.models import Post, PostStatus
from app.telegram.bot import create_telegram_client

logger = logging.getLogger(__name__)


async def publish_post_to_telegram(
    db: AsyncSession,
    post: Post,
    client: TelegramClient | None = None,
    target_channel: str | None = None,
) -> Post:
    """Публикует пост в Telegram-канал и обновляет его статус в базе данных."""
    # Защита от повторной отправки при повторной доставке задачи брокером (at-least-once)
    # или ручном перезапуске: уже опубликованные посты пропускаем без обращения к Telegram.
    if post.status == PostStatus.PUBLISHED:
        logger.info("Пост id=%s уже опубликован, повторная отправка пропущена.", post.id)
        return post

    if not post.generated_text or not post.generated_text.strip():
        post.status = PostStatus.FAILED
        post.error_message = "Пустой текст поста: публикация невозможна"
        await db.commit()
        await db.refresh(post)
        return post

    channel = target_channel or settings.TG_TARGET_CHANNEL
    owns_client = client is None
    tg_client = client or create_telegram_client()

    try:
        if owns_client:
            await tg_client.connect()

        await tg_client.send_message(channel, post.generated_text)
        post.status = PostStatus.PUBLISHED
        post.published_at = datetime.now(tz=UTC)
        post.error_message = None
        logger.info("Пост id=%s успешно опубликован в канал %s.", post.id, channel)
    except (RPCError, OSError, ValueError) as exc:
        # Переводим пост в статус FAILED и сохраняем причину для мониторинга в /api/posts/errors
        logger.error("Ошибка публикации поста id=%s в Telegram: %s", post.id, exc)
        post.status = PostStatus.FAILED
        post.error_message = f"Telegram publish error: {exc}"
    finally:
        if owns_client and tg_client.is_connected():
            await tg_client.disconnect()

    # Фиксируем итоговый статус (PUBLISHED или FAILED) в БД в любом исходе
    await db.commit()
    await db.refresh(post)
    return post
