"""Асинхронный парсер постов из публичных Telegram-каналов через Telethon."""

from datetime import UTC

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from telethon import TelegramClient

from app.models import Keyword, NewsItem, Source, SourceType, TopicProfile
from app.news_parser.service import create_news_if_new, resolve_source_filter_rules
from app.telegram.bot import create_telegram_client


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
        select(Source)
        .options(selectinload(Source.profile).selectinload(TopicProfile.keywords))
        .where(Source.type == SourceType.TG, Source.enabled.is_(True))
    )
    sources = list(sources_res.scalars().all())
    if not sources:
        return []

    kw_res = await db.execute(select(Keyword.word))
    fallback_keywords = list(kw_res.scalars().all())

    owns_client = client is None
    tg_client = client or create_telegram_client()
    saved_items: list[NewsItem] = []

    try:
        if owns_client:
            await tg_client.connect()

        for source in sources:
            rules = resolve_source_filter_rules(source, fallback_keywords)
            if rules is None:
                continue
            keywords, exclude_keywords, profile_id = rules

            async for message in tg_client.iter_messages(source.url, limit=messages_limit):
                raw_text = (getattr(message, "message", None) or "").strip()
                if not raw_text:
                    continue

                pub_date = message.date
                if pub_date.tzinfo is None:
                    pub_date = pub_date.replace(tzinfo=UTC)

                news_item = await create_news_if_new(
                    db,
                    source_name=source.name,
                    title=_extract_title(raw_text),
                    summary=raw_text[:500],
                    published_at=pub_date,
                    url=_build_message_url(source.url, message.id),
                    raw_text=raw_text,
                    keywords=keywords,
                    exclude_keywords=exclude_keywords,
                    profile_id=profile_id,
                )
                if news_item is not None:
                    saved_items.append(news_item)
    finally:
        if owns_client and tg_client.is_connected():
            await tg_client.disconnect()

    if saved_items:
        await db.commit()
        for item in saved_items:
            await db.refresh(item)
    return saved_items
