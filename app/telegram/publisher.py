"""Сервис публикации сгенерированных постов в Telegram-канал (Bot API / Telethon / Dry Run)."""

import logging
from datetime import UTC, datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError

from app.config import settings
from app.models import NewsItem, Post, PostStatus, TopicProfile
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
    # Запасной вариант: пробуем стандартный HTTP-заголовок Retry-After или ставим 30 сек.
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
        # Если Telegram просит притормозить (HTTP 429), поднимаем TelegramRateLimitError
        # до вызова raise_for_status(), чтобы сохранить точное значение retry_after.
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
        # Telethon хранит требуемую паузу в атрибуте exc.seconds.
        raise TelegramRateLimitError(retry_after=exc.seconds) from exc
    finally:
        if owns_client and tg_client.is_connected():
            await tg_client.disconnect()


async def _resolve_target_channel(
    db: AsyncSession,
    post: Post,
    explicit_channel: str | None,
) -> str:
    """Определяет целевой канал: явный параметр -> канал пресета -> глобальный из .env."""
    if explicit_channel:
        return explicit_channel

    news = await db.get(NewsItem, post.news_id)
    if news and news.profile_id is not None:
        profile = await db.get(TopicProfile, news.profile_id)
        if profile and profile.target_channel:
            return profile.target_channel

    return settings.TG_TARGET_CHANNEL


async def publish_post_to_telegram(
    db: AsyncSession,
    post: Post,
    client: TelegramClient | None = None,
    target_channel: str | None = None,
) -> Post:
    """Отправляет пост в канал и переводит его в статус PUBLISHED или FAILED."""
    # Идемпотентность: защита от дублей в канале при повторной доставке задачи брокером.
    if post.status == PostStatus.PUBLISHED:
        return post

    if not post.generated_text or not post.generated_text.strip():
        post.status = PostStatus.FAILED
        post.error_message = "Пустой текст поста: публикация невозможна"
        await db.commit()
        await db.refresh(post)
        return post

    channel = await _resolve_target_channel(db, post, target_channel)
    # Гарантируем соблюдение лимита Telegram (4096 символов) перед отправкой любым транспортом.
    safe_text = truncate_telegram_message(post.generated_text)

    try:
        if settings.TELEGRAM_DRY_RUN:
            logger.info("[DRY RUN] Пост post_id=%s подготовлен для %s", post.id, channel)
        elif settings.TG_BOT_TOKEN and client is None:
            await _send_via_bot_api(settings.TG_BOT_TOKEN, channel, safe_text)
        else:
            await _send_via_telethon(channel, safe_text, client=client)

        post.status = PostStatus.PUBLISHED
        post.published_at = datetime.now(UTC)
        post.error_message = None
    except TelegramRateLimitError:
        # Не помечаем пост как FAILED — пробрасываем исключение наверх,
        # чтобы задача Celery отложила повторную публикацию через retry(countdown=...).
        raise
    except (RPCError, httpx.HTTPError, OSError, ValueError) as exc:
        logger.error("Ошибка публикации post_id=%s в Telegram: %s", post.id, exc)
        post.status = PostStatus.FAILED
        post.error_message = f"Telegram publish error: {exc}"

    await db.commit()
    await db.refresh(post)
    return post


async def send_post_for_moderation(
    db: AsyncSession,
    post: Post,
) -> bool:
    """Отправляет карточку сгенерированного поста администраторам на премодерацию."""
    if post.status != PostStatus.GENERATED or not post.generated_text:
        return False

    channel = await _resolve_target_channel(db, post, explicit_channel=None)
    header = f"📝 Пост #{post.id} на модерацию (канал: {channel}):\n\n"
    preview_text = truncate_telegram_message(f"{header}{post.generated_text}")

    if settings.TELEGRAM_DRY_RUN:
        logger.info("[DRY RUN] Карточка модерации post_id=%s отправлена админам", post.id)
        return True

    if not settings.TG_BOT_TOKEN or not settings.TG_ADMIN_IDS:
        logger.warning(
            "MODERATION_REQUIRED=True, но TG_BOT_TOKEN или TG_ADMIN_IDS не заданы (post_id=%s)",
            post.id,
        )
        return False

    url = f"https://api.telegram.org/bot{settings.TG_BOT_TOKEN}/sendMessage"
    inline_keyboard = {
        "inline_keyboard": [
            [
                {"text": "✅ Опубликовать", "callback_data": f"approve_post:{post.id}"},
                {"text": "🗑 Отклонить", "callback_data": f"reject_post:{post.id}"},
            ]
        ]
    }

    sent_any = False
    async with httpx.AsyncClient(timeout=settings.HTTP_TIMEOUT) as http_client:
        for admin_id in settings.TG_ADMIN_IDS:
            try:
                resp = await http_client.post(
                    url,
                    json={
                        "chat_id": admin_id,
                        "text": preview_text,
                        "disable_web_page_preview": True,
                        "reply_markup": inline_keyboard,
                    },
                )
                resp.raise_for_status()
                sent_any = True
            except httpx.HTTPError as exc:
                logger.error(
                    "Ошибка отправки карточки модерации post_id=%s админу %s: %s",
                    post.id,
                    admin_id,
                    exc,
                )
    return sent_any
