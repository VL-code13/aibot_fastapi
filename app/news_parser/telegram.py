"""Асинхронный парсер постов из публичных Telegram-каналов через Telethon."""

from datetime import UTC

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import TelegramClient

from app.config import settings  # <-- ДОБАВЛЕНО
from app.models import Keyword, NewsItem, Source, SourceType
from app.telegram.bot import create_telegram_client
from app.utils import compute_content_hash, matches_keywords, matches_language  # <-- ИЗМЕНЕНО


def _extract_title(text: str, max_len: int = 120) -> str:
    """Формирует заголовок новости из первой непустой строки сообщения Telegram."""
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if len(first_line) <= max_len:
        return first_line
    return first_line[: max_len - 1].rstrip() + "…"


def _build_message_url(channel_ref: str, message_id: int) -> str | None:
    """Формирует публичную ссылку на пост в Telegram, если указан @username канала."""
    clean_ref = channel_ref.strip()
    if clean_ref.startswith("https://t.me/"):
        username = clean_ref.removeprefix("https://t.me/").strip("/")
    elif clean_ref.startswith("@"):
        username = clean_ref[1:]
    else:
        return None
    return f"https://t.me/{username}/{message_id}" if username else None


async def parse_telegram_sources(
    db: AsyncSession,
    client: TelegramClient | None = None,
    messages_limit: int = 20,
) -> list[NewsItem]:
    """Собирает, фильтрует и сохраняет новые посты из всех активных Telegram-каналов."""
    sources_res = await db.execute(
        select(Source).where(Source.type == SourceType.TG, Source.enabled.is_(True))
    )
    sources = list(sources_res.scalars().all())
    if not sources:
        return []

    kw_res = await db.execute(select(Keyword.word))
    keywords = list(kw_res.scalars().all())

    owns_client = client is None
    tg_client = client or create_telegram_client()
    saved_items: list[NewsItem] = []

    try:
        if owns_client:
            await tg_client.connect()

        for source in sources:
            async for message in tg_client.iter_messages(source.url, limit=messages_limit):
                raw_text = (getattr(message, "message", None) or "").strip()
                if not raw_text:
                    continue  # Пропускаем пустые сообщения

                # <-- ДОБАВЛЕНО: фильтрация по разрешённым языкам
                if not matches_language(raw_text, settings.ALLOWED_LANGUAGES):
                    continue

                if not matches_keywords(raw_text, keywords):
                    continue  # Пропускаем сообщения, не содержащие ключевых слов

                title = _extract_title(raw_text)
                msg_url = _build_message_url(source.url, message.id)
                content_hash = compute_content_hash(source=source.name, title=title, url=msg_url)

                exists = await db.execute(
                    select(NewsItem.id).where(NewsItem.content_hash == content_hash)
                )
                if exists.scalar_one_or_none() is not None:
                    continue  # Пропускаем дубликаты

                pub_date = message.date
                if pub_date.tzinfo is None:
                    pub_date = pub_date.replace(tzinfo=UTC)

                news_item = NewsItem(
                    content_hash=content_hash,
                    title=title,
                    url=msg_url,
                    summary=raw_text[:500],  # Ограничиваем длину summary до 500 символов
                    source=source.name,
                    published_at=pub_date,
                    raw_text=raw_text,
                )
                db.add(news_item)
                saved_items.append(news_item)
    finally:
        if owns_client and tg_client.is_connected():
            await tg_client.disconnect()

    if saved_items:
        await db.commit()
        for item in saved_items:
            await db.refresh(item)
    return saved_items
