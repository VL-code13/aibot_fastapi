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
    """Превращает дату публикации из формата RSS-ленты в объект datetime (UTC)."""
    # В разных RSS-лентах дата лежит либо в 'published_parsed', либо в 'updated_parsed'.
    parsed: struct_time | None = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        # Берём первые 6 чисел (год, месяц, день, час, минута, секунда) и ставим часовой пояс UTC.
        return datetime(*parsed[:6], tzinfo=UTC)
    return datetime.now(UTC)


async def fetch_rss_feed(url: str, timeout: float = 15.0) -> feedparser.FeedParserDict:
    """Скачивает XML-код RSS-ленты по сети и разбирает его на список новостей."""
    # Используем асинхронный httpx, чтобы не блокировать event loop при ожидании ответа сайта.
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await client.get(
            url,
            # Передаём User-Agent, чтобы сайты не отклоняли запрос как безымянный скрипт.
            headers={
                "User-Agent": "AIBotNewsParser/0.1 (+https://github.com/VL-code13/aibot_fastapi)"
            },
        )
        response.raise_for_status()
        # Выносим синхронный парсинг XML в отдельный поток, чтобы не тормозить асинхронный цикл.
        return await asyncio.to_thread(feedparser.parse, response.text)


async def parse_site_sources(db: AsyncSession) -> list[NewsItem]:
    """Проходит по всем включённым сайтам из базы, фильтрует новости и сохраняет новые."""
    # 1. Загружаем из таблицы `sources` только активные сайты (type == SITE, enabled == True).
    sources_res = await db.execute(
        select(Source).where(Source.type == SourceType.SITE, Source.enabled.is_(True))
    )
    sources = list(sources_res.scalars().all())
    if not sources:
        return []

    # 2. Загружаем список всех ключевых слов для фильтрации до вызова OpenAI API.
    kw_res = await db.execute(select(Keyword.word))
    keywords = list(kw_res.scalars().all())

    saved_items: list[NewsItem] = []

    # 3. По очереди обходим каждый сайт-источник.
    for source in sources:
        feed = await fetch_rss_feed(source.url)
        feed_lang = feed.feed.get("language")

        # 4. Перебираем каждую отдельную новость (entry) внутри скачанной ленты.
        for entry in feed.entries:
            title = clean_html(entry.get("title", ""))
            if not title:
                continue

            link: str | None = entry.get("link")
            raw_summary = entry.get("summary") or entry.get("description") or title
            summary = clean_html(raw_summary)

            full_text = f"{title} {summary}"
            entry_lang = entry.get("language") or feed_lang

            # Фильтр №1: отсеиваем новости на неподходящем языке.
            if not matches_language(
                full_text,
                settings.ALLOWED_LANGUAGES,
                hint_lang=entry_lang,
            ):
                continue

            # Фильтр №2: отсеиваем новости без совпадений по ключевым словам.
            if not matches_keywords(full_text, keywords):
                continue

            # Фильтр №3 (идемпотентность): проверяем SHA-256 отпечаток новости на дубликаты в БД.
            content_hash = compute_content_hash(
                source=source.name,
                title=title,
                url=link,
            )
            exists = await db.execute(
                select(NewsItem.id).where(NewsItem.content_hash == content_hash)
            )
            if exists.scalar_one_or_none() is not None:
                continue

            # 5. Добавляем новую запись в сессию SQLAlchemy.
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

    # 6. Сохраняем все собранные новости одной транзакцией в PostgreSQL.
    if saved_items:
        await db.commit()
        # Синхронизируем объекты с БД, чтобы подтянулись серверные поля (например, created_at).
        for item in saved_items:
            await db.refresh(item)

    return saved_items
