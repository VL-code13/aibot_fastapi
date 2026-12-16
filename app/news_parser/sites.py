"""Асинхронный парсер новостей с веб-сайтов (RSS/Atom ленты)."""

import asyncio
import logging
from datetime import UTC, datetime
from time import struct_time

import feedparser
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import Keyword, NewsItem, Source, SourceType, TopicProfile
from app.news_parser.service import create_news_if_new, resolve_source_filter_rules
from app.utils import clean_html

logger = logging.getLogger(__name__)

# Временные HTTP-ошибки сервера или лимиты запросов, при которых имеет смысл повторить запрос.
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

# Максимальный допустимый размер RSS/Atom ленты (5 МБ).
# Защищает оперативную память воркера от падения (OOM), если в источник добавят огромный XML-дамп
# или бинарный файл.
MAX_RSS_RESPONSE_BYTES = 5 * 1024 * 1024


class RSSResponseTooLargeError(ValueError):
    """Исключение при превышении максимально допустимого размера RSS-ленты."""


def _parse_published_date(entry: dict) -> datetime:
    """Преобразует кортеж времени из записи RSS в timezone-aware datetime (UTC)."""
    parsed: struct_time | None = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        return datetime(*parsed[:6], tzinfo=UTC)
    return datetime.now(UTC)


async def _download_bounded_text(
    client: httpx.AsyncClient,
    url: str,
    timeout: float,
    limit: int | None = None,
) -> str:
    """Скачивает тело RSS-ленты потоком с контролем максимального размера и общего времени."""
    limit = limit if limit is not None else MAX_RSS_RESPONSE_BYTES
    headers = {"User-Agent": "AIBotNewsParser/0.1 (+https://github.com/VL-code13/aibot_fastapi)"}

    # Общий дедлайн asyncio.timeout защищает от медленных серверов (атака Slowloris),
    # которые отдают по 1 байту каждые несколько секунд и сбрасывают обычный read-таймаут.
    async with asyncio.timeout(timeout):
        async with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()

            # 1. Быстрая отсечка по заголовку Content-Length до чтения тела ответа.
            content_length = response.headers.get("Content-Length")
            if content_length and content_length.isdigit() and int(content_length) > limit:
                raise RSSResponseTooLargeError(
                    f"Размер RSS-ленты ({content_length} байт) превышает лимит {limit} байт"
                )

            # 2. Потоковое чтение чанками с контролем накопленного объёма в памяти.
            chunks: list[bytes] = []
            total_bytes = 0
            async for chunk in response.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > limit:
                    raise RSSResponseTooLargeError(
                        f"RSS-лента превысила максимальный размер {limit} байт при загрузке"
                    )
                chunks.append(chunk)

            encoding = response.encoding or "utf-8"
            return b"".join(chunks).decode(encoding, errors="replace")


async def fetch_rss_feed(
    url: str,
    timeout: float = 15.0,
    max_retries: int = 3,
    backoff_base: float = 1.0,
) -> feedparser.FeedParserDict:
    """Скачивает RSS/Atom ленту с экспоненциальной задержкой при временных сбоях сети."""
    last_exc: Exception | None = None

    # Переиспользуем один AsyncClient на все попытки, чтобы не открывать лишние TCP/TLS-сессии.
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        for attempt in range(1, max_retries + 1):
            try:
                raw_xml = await _download_bounded_text(client=client, url=url, timeout=timeout)
                # feedparser — синхронный CPU-bound парсер XML; выносим его в пул потоков,
                # чтобы не блокировать асинхронный event loop на крупных лентах.
                return await asyncio.to_thread(feedparser.parse, raw_xml)
            except RSSResponseTooLargeError:
                # Превышение лимита размера — постоянная проблема источника, повторы не помогут.
                raise
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                # Клиентские ошибки (403 Forbidden, 404 Not Found) не исправятся при повторе.
                if exc.response.status_code not in _RETRYABLE_STATUS_CODES:
                    raise
            except (httpx.RequestError, TimeoutError) as exc:
                # Сетевые сбои (таймаут, обрыв соединения, DNS) считаем временными и повторяем.
                last_exc = exc

            if attempt < max_retries:
                # Экспоненциальный backoff (1s -> 2s -> 4s) снижает нагрузку на удалённый сервер.
                delay = backoff_base * (2 ** (attempt - 1))
                logger.warning(
                    "Попытка %d/%d загрузки %s не удалась (%s). Повтор через %.1f с...",
                    attempt,
                    max_retries,
                    url,
                    last_exc,
                    delay,
                )
                await asyncio.sleep(delay)

    assert last_exc is not None
    raise last_exc


async def parse_site_sources(db: AsyncSession) -> list[NewsItem]:
    """Собирает, фильтрует и сохраняет новые статьи со всех активных RSS-источников."""
    # Загружаем активные сайты вместе с привязанными тематическими профилями и их словами.
    sources_res = await db.execute(
        select(Source)
        .options(selectinload(Source.profile).selectinload(TopicProfile.keywords))
        .where(Source.type == SourceType.SITE, Source.enabled.is_(True))
    )
    sources = list(sources_res.scalars().all())
    if not sources:
        return []

    # Общий словарь слов используется для источников без профиля (profile_id=None).
    kw_res = await db.execute(select(Keyword.word))
    fallback_keywords = list(kw_res.scalars().all())

    saved_items: list[NewsItem] = []

    for source in sources:
        rules = resolve_source_filter_rules(source, fallback_keywords)
        if rules is None:
            # Привязанный тематический профиль поставлен на паузу — пропускаем источник.
            continue
        keywords, exclude_keywords, profile_id = rules

        try:
            feed = await fetch_rss_feed(source.url)
        except Exception:
            # Изоляция сбоев (Fault Isolation): недоступность одного сайта не должна
            # прерывать сбор новостей с остальных рабочих источников в этом цикле.
            logger.exception("Не удалось загрузить RSS-источник '%s' (%s)", source.name, source.url)
            continue

        # Язык всего фида используем как запасной (hint_lang), если у записи нет своего тега.
        feed_lang = feed.feed.get("language")

        for entry in feed.entries:
            title = clean_html(entry.get("title", ""))
            if not title:
                continue

            link: str | None = entry.get("link")
            raw_summary = entry.get("summary") or entry.get("description") or title
            summary = clean_html(raw_summary)
            entry_lang = entry.get("language") or feed_lang

            # Единый сервисный хелпер проверяет язык, стоп-слова, ключи профиля и уникальность.
            news_item = await create_news_if_new(
                db,
                source_name=source.name,
                title=title,
                summary=summary,
                published_at=_parse_published_date(entry),
                url=link,
                keywords=keywords,
                exclude_keywords=exclude_keywords,
                profile_id=profile_id,
                hint_lang=entry_lang,
            )
            if news_item is not None:
                saved_items.append(news_item)

    # Фиксируем все собранные новости одной атомарной транзакцией в конце прохода.
    if saved_items:
        await db.commit()
        for item in saved_items:
            await db.refresh(item)

    return saved_items
