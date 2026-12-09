"""Общая логика фильтрации, дедупликации и подготовки новостей к сохранению."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import NewsItem
from app.utils import compute_content_hash, matches_keywords, matches_language


async def create_news_if_new(
    db: AsyncSession,
    *,
    source_name: str,
    title: str,
    summary: str,
    published_at: datetime,
    url: str | None = None,
    raw_text: str | None = None,
    keywords: list[str],
    hint_lang: str | None = None,
) -> NewsItem | None:
    """Проверяет фильтры, уникальность и добавляет новость в сессию БД (без commit)."""
    text_to_check = raw_text or f"{title} {summary}"

    if not matches_language(text_to_check, settings.ALLOWED_LANGUAGES, hint_lang=hint_lang):
        return None

    if not matches_keywords(text_to_check, keywords):
        return None

    content_hash = compute_content_hash(source=source_name, title=title, url=url)
    exists = await db.execute(select(NewsItem.id).where(NewsItem.content_hash == content_hash))
    if exists.scalar_one_or_none() is not None:
        return None

    news_item = NewsItem(
        content_hash=content_hash,
        title=title,
        url=url,
        summary=summary,
        source=source_name,
        published_at=published_at,
        raw_text=raw_text,
    )
    db.add(news_item)
    return news_item
