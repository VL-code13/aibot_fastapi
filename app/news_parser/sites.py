"""Асинхронный парсер новостей с веб-сайтов (RSS/Atom ленты)."""

import asyncio
from datetime import UTC, datetime
from time import struct_time

import feedparser
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Keyword, NewsItem, Source, SourceType
from app.utils import clean_html, compute_content_hash, matches_keywords, matches_language


def _parse_published_date(entry: dict) -> datetime:
    """Преобразует дату публикации записи RSS в timezone-aware datetime (UTC)."""
    parsed: struct_time | None = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        return datetime(*parsed[:6], tzinfo=UTC)
    return datetime.now(UTC)  # Если дата не указана, используем текущую дату и время в UTC


async def fetch_rss_feed(url: str, timeout: float = 15.0) -> feedparser.FeedParserDict:
    """Асинхронно скачивает RSS/Atom ленту и разбирает её через feedparser."""
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await client.get(
            url,
            headers={
                "User-Agent": "AIBotNewsParser/0.1 (+https://github.com/VL-code13/aibot_fastapi)"
            },
        )
        response.raise_for_status()
        return await asyncio.to_thread(feedparser.parse, response.text)


async def parse_site_sources(db: AsyncSession) -> list[NewsItem]:
    """Собирает, фильтрует и сохраняет новые статьи со всех активных RSS-источников."""
    sources_res = await db.execute(
        select(Source).where(Source.type == SourceType.SITE, Source.enabled.is_(True))
    )
    sources = list(sources_res.scalars().all())
    if not sources:
        return []

    kw_res = await db.execute(select(Keyword.word))
    keywords = list(kw_res.scalars().all())

    saved_items: list[NewsItem] = []

    for source in sources:
        feed = await fetch_rss_feed(source.url)
        feed_lang = feed.feed.get("language")

        for entry in feed.entries:
            title = clean_html(entry.get("title", ""))
            if not title:
                continue  # Пропускаем записи без заголовка

            link: str | None = entry.get("link")
            raw_summary = entry.get("summary") or entry.get("description") or title
            summary = clean_html(raw_summary)

            full_text = f"{title} {summary}"
            entry_lang = entry.get("language") or feed_lang

            if not matches_language(full_text, settings.ALLOWED_LANGUAGES, hint_lang=entry_lang):
                continue  # Пропускаем новости на неподходящем языке

            if not matches_keywords(f"{title} {summary}", keywords):
                continue  # Пропускаем записи, не содержащие ключевых слов

            content_hash = compute_content_hash(source=source.name, title=title, url=link)
            exists = await db.execute(
                select(NewsItem.id).where(NewsItem.content_hash == content_hash)
            )

            if exists.scalar_one_or_none() is not None:
                continue  # Пропускаем дубликаты

            news_item = NewsItem(
                content_hash=content_hash,
                title=title,
                url=link,
                summary=summary,
                source=source.name,
                published_at=_parse_published_date(entry),
            )
            db.add(news_item)
            saved_items.append(news_item)

        if saved_items:
            await db.commit()
            for item in saved_items:
                await db.refresh(item)

        return saved_items
