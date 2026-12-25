"""Сервис публикации сгенерированных постов в Telegram-канал (Bot API / Telethon / Dry Run)."""

import logging
from datetime import UTC, datetime

import httpx
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError

from app.config import settings
from app.models import Post, PostStatus
from app.telegram.bot import create_telegram_client
from app.utils import truncate_telegram_message

logger = logging.getLogger(__name__)


class TelegramRateLimitError(Exception):
    """Исключение при превышении лимита частоты отправки в Telegram (HTTP 429 / FloodWait).

    Выделено в отдельный класс, чтобы задача Celery могла отличить временную задержку
    от критической ошибки (неверный токен, нет прав) и отложить повторную отправку
    ровно на время retry_after, не переводя пост в статус FAILED.
    """

    def __init__(self, retry_after: int, message: str = "") -> None:
        self.retry_after = max(1, int(retry_after))
        super().__init__(message or f"Telegram rate limit: retry after {self.retry_after}s")


def _extract_bot_api_retry_after(response: httpx.Response) -> int:
    """Извлекает время ожидания (в секундах) из ответа Telegram Bot API при HTTP 429."""
    try:
        payload = response.json()
        retry_after = payload.get("parameters", {}).get("retry_after")
        if retry_after is not None:
            return int(retry_after)
    except (ValueError, TypeError):
        pass
    header_val = response.headers.get("Retry-After", "")
    return int(header_val) if header_val.isdigit() else 30


async def _send_via_bot_api(token: str, channel: str, text: str) -> None:
    """Отправляет сообщение в канал через HTTPS Telegram Bot API."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with httpx.AsyncClient(timeout=settings.HTTP_TIMEOUT) as http_client:
        response = await http_client.post(
            url,
            json={
                "chat_id": channel,
                "text": text,
                "disable_web_page_preview": True,
            },
        )
        if response.status_code == 429:
            retry_after = _extract_bot_api_retry_after(response)
            raise TelegramRateLimitError(retry_after=retry_after)

        response.raise_for_status()


async def _send_via_telethon(
    channel: str,
    text: str,
    client: TelegramClient | None = None,
) -> None:
    """Отправляет сообщение в канал через MTProto-клиент Telethon."""
    owns_client = client is None
    tg_client = client or create_telegram_client()

    try:
        if owns_client:
            await tg_client.connect()
        await tg_client.send_message(channel, text)
    except FloodWaitError as exc:
        raise TelegramRateLimitError(retry_after=exc.seconds) from exc
    finally:
        if owns_client and tg_client.is_connected():
            await tg_client.disconnect()


async def _claim_post_for_publishing(db: AsyncSession, post_id: int) -> bool:
    """Атомарно переводит пост из GENERATED в PUBLISHING.

    Возвращает True только тому воркеру, который реально изменил строку,
    исключая двойную публикацию при параллельном запуске задач.
    """
    result = await db.execute(
        update(Post)
        .where(Post.id == post_id, Post.status == PostStatus.GENERATED)
        .values(status=PostStatus.PUBLISHING, error_message=None)
    )
    await db.commit()
    return result.rowcount == 1


async def publish_post_to_telegram(
    db: AsyncSession,
    post: Post,
    client: TelegramClient | None = None,
    target_channel: str | None = None,
) -> Post:
    """Отправляет пост в канал и переводит его в статус PUBLISHED или FAILED."""
    # Идемпотентность: защита от дублей в канале при повторной доставке задачи брокером.
    if post.status in (PostStatus.PUBLISHED, PostStatus.PUBLISHING):
        return post

    if not post.generated_text or not post.generated_text.strip():
        post.status = PostStatus.FAILED
        post.error_message = "Пустой текст поста: публикация невозможна"
        await db.commit()
        await db.refresh(post)
        return post

    channel = target_channel or settings.TG_TARGET_CHANNEL
    # В режиме DRY RUN не переводим пост в PUBLISHED и не заполняем published_at,
    # чтобы тестовый запуск не маскировался под реальную публикацию.
    if settings.TELEGRAM_DRY_RUN:
        logger.info("[DRY RUN] Пост post_id=%s подготовлен для %s", post.id, channel)
        return post

    # Атомарный захват поста до любого сетевого вызова в Telegram.
    claimed = await _claim_post_for_publishing(db, post.id)
    if not claimed:
        logger.info("Пост post_id=%s уже в работе или опубликован, пропуск.", post.id)
        await db.refresh(post)
        return post

    # Гарантируем соблюдение лимита Telegram (4096 символов) перед отправкой любым транспортом.
    safe_text = truncate_telegram_message(post.generated_text)

    try:
        if settings.TG_BOT_TOKEN and client is None:
            await _send_via_bot_api(settings.TG_BOT_TOKEN, channel, safe_text)
        else:
            await _send_via_telethon(channel, safe_text, client=client)

        post.status = PostStatus.PUBLISHED
        post.published_at = datetime.now(UTC)
        post.error_message = None
    except TelegramRateLimitError:
        # Возвращаем статус GENERATED, чтобы при повторной попытке retry
        # воркер снова смог атомарно захватить пост.
        post.status = PostStatus.GENERATED
        await db.commit()
        raise
    except (RPCError, httpx.HTTPError, OSError, ValueError) as exc:
        logger.error("Ошибка публикации post_id=%s в Telegram: %s", post.id, exc)
        post.status = PostStatus.FAILED
        post.error_message = f"Telegram publish error: {exc}"

    await db.commit()
    await db.refresh(post)
    return post
