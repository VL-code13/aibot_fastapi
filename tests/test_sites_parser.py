"""Тесты утилит дедупликации и асинхронного RSS-парсера сайтов."""

import feedparser
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Keyword, NewsItem, Source, SourceType
from app.news_parser.sites import parse_site_sources
from app.utils import clean_html, compute_content_hash, matches_keywords

SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0">
<channel>
    <title>Habr Python</title>
    <item>
        <title>Новый релиз FastAPI 0.165</title>
        <link>https://habr.com/ru/articles/1001/</link>
        <description>
            &lt;p&gt;Обзор &lt;b&gt;асинхронных&lt;/b&gt; возможностей фреймворка.&lt;/p&gt;
        </description>
    </item>
    <item>
        <title>Рецепт домашнего борща</title>
        <link>https://habr.com/ru/articles/1002/</link>
        <description>Пошаговое руководство по кулинарии.</description>
    </item>
</channel>
</rss>
"""


def test_utils_cleaning_and_hashing():
    """Проверка очистки HTML и стабильности SHA-256 хеша для URL и заголовков."""
    assert clean_html("<p>Привет, <b>мир</b>!&nbsp;</p>") == "Привет, мир!"

    h1 = compute_content_hash("Habr", "Новость", "https://example.com/1 ")
    h2 = compute_content_hash("Habr", "Другой заголовок", "HTTPS://EXAMPLE.COM/1")
    assert h1 == h2

    tg_h1 = compute_content_hash("@channel", "Пост 1", None)
    tg_h2 = compute_content_hash("@channel", "Пост 2", None)
    assert tg_h1 != tg_h2


def test_matches_keywords():
    """Проверка фильтрации по ключевым словам с учётом пустого фильтра."""
    assert matches_keywords("Любой текст", []) is True
    assert matches_keywords("Вышел FastAPI 0.165", ["python", "fastapi"]) is True
    assert matches_keywords("Рецепт домашнего борща", ["python", "fastapi"]) is False


async def test_parse_site_sources_filtering_and_deduplication(
    db_session: AsyncSession, monkeypatch
):
    """Проверка сбора новостей, фильтрации по ключам, игнора disabled и защиты от дублей."""
    active_source = Source(
        type=SourceType.SITE,
        name="Habr",
        url="https://habr.com/ru/rss/articles/",
        enabled=True,
    )
    disabled_source = Source(
        type=SourceType.SITE,
        name="Disabled Feed",
        url="https://disabled.example.com/rss",
        enabled=False,
    )
    keyword = Keyword(word="fastapi")
    db_session.add_all([active_source, disabled_source, keyword])
    await db_session.commit()

    fetched_urls: list[str] = []

    async def _fake_fetch_rss(url: str, timeout: float = 15.0):
        fetched_urls.append(url)
        return feedparser.parse(SAMPLE_RSS)

    monkeypatch.setattr("app.news_parser.sites.fetch_rss_feed", _fake_fetch_rss)

    # 1. Первый прогон: должен опросить только active_source и сохранить 1 новость про FastAPI
    first_batch = await parse_site_sources(db_session)
    assert fetched_urls == ["https://habr.com/ru/rss/articles/"]
    assert len(first_batch) == 1
    assert first_batch[0].title == "Новый релиз FastAPI 0.165"
    assert first_batch[0].summary == "Обзор асинхронных возможностей фреймворка."

    # 2. Повторный прогон по той же ленте: дубли не должны создаваться
    second_batch = await parse_site_sources(db_session)
    assert second_batch == []

    total_res = await db_session.execute(select(NewsItem))
    assert len(total_res.scalars().all()) == 1


def test_compute_content_hash_strips_utm_and_tracking_params() -> None:
    """Проверяет, что UTM-метки и порядок query-параметров не создают дубликатов."""
    from app.utils import compute_content_hash, normalize_url

    url_clean = "https://example.com/news/python-release?id=42&page=1"
    url_with_utm = (
        "HTTPS://Example.COM/news/python-release/"
        "?utm_source=rss&page=1&utm_medium=feed&id=42&fbclid=abc123#comments"
    )

    assert normalize_url(url_with_utm) == url_clean
    assert compute_content_hash("Site", "Title 1", url_clean) == compute_content_hash(
        "Site", "Title 2", url_with_utm
    )


async def test_fetch_rss_feed_retries_on_transient_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет повторную попытку при временной ошибке 503 и успешный парсинг со 2-го раза."""
    import httpx

    from app.news_parser.sites import fetch_rss_feed

    attempts = 0
    sample_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Test</title>
    <item><title>Python 3.13</title><link>https://example.com/1</link></item>
    </channel></rss>"""

    # MockTransport перехватывает любые HTTP-запросы httpx (и get, и потоковый stream),
    # не выпуская тест в реальный интернет.
    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503)
        return httpx.Response(200, text=sample_xml)

    transport = httpx.MockTransport(_handler)
    # Подменяем внутренний метод _init_transport, чтобы каждый созданный AsyncClient
    # автоматически использовал наш тестовый MockTransport.
    monkeypatch.setattr(httpx.AsyncClient, "_init_transport", lambda self, **kw: transport)

    # Передаём backoff_base=0.0, чтобы не замедлять прогон тестов ожиданием.
    feed = await fetch_rss_feed("https://example.com/rss", max_retries=2, backoff_base=0.0)
    assert attempts == 2
    assert len(feed.entries) == 1
    assert feed.entries[0]["title"] == "Python 3.13"


async def test_parse_site_sources_isolates_failing_source(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет, что сбой одного источника не останавливает сбор с остальных рабочих сайтов."""
    import feedparser

    from app.models import Source, SourceType
    from app.news_parser import sites

    db_session.add_all(
        [
            Source(type=SourceType.SITE, name="Broken", url="https://broken.example/rss"),
            Source(type=SourceType.SITE, name="Working", url="https://working.example/rss"),
        ]
    )
    await db_session.commit()

    async def fake_fetch(url: str, **kwargs: object) -> feedparser.FeedParserDict:
        if "broken" in url:
            raise RuntimeError("Connection timeout")
        return feedparser.parse(
            """<rss version="2.0"><channel><language>ru</language>
            <item><title>Рабочая новость про Python</title>
            <link>https://working.example/post-1</link></item>
            </channel></rss>"""
        )

    monkeypatch.setattr(sites, "fetch_rss_feed", fake_fetch)

    saved = await sites.parse_site_sources(db_session)
    assert len(saved) == 1
    assert saved[0].source == "Working"


async def test_semantic_deduplication_blocks_paraphrased_news(db_session: AsyncSession) -> None:
    """Проверяет, что пересказ той же новости с другого сайта отсекается по TF-IDF."""
    from datetime import UTC, datetime

    from app.news_parser.service import create_news_if_new

    now = datetime.now(UTC)

    # 1. Первая новость с сайта Habr проходит все фильтры и сохраняется.
    first = await create_news_if_new(
        db_session,
        source_name="Habr",
        title="OpenAI представила новую быструю модель GPT-5 для разработчиков",
        summary="Компания OpenAI анонсировала выпуск новой модели GPT-5 с поддержкой API.",
        published_at=now,
        url="https://habr.com/ru/news/1001/",
        keywords=[],
    )
    assert first is not None

    # 2. Пересказ той же новости с сайта VC.ru с другим URL и слегка изменённым заголовком.
    duplicate = await create_news_if_new(
        db_session,
        source_name="VC.ru",
        title="Компания OpenAI выпустила новую модель GPT-5 для разработчиков API",
        summary="Разработчики получили доступ к новой быстрой модели GPT-5 от OpenAI.",
        published_at=now,
        url="https://vc.ru/ai/9999-openai-gpt5",
        keywords=[],
    )
    assert duplicate is None

    # 3. Новость на совершенно другую тему спокойно проходит.
    different = await create_news_if_new(
        db_session,
        source_name="VC.ru",
        title="Вышел релиз фреймворка FastAPI с улучшенной валидацией схем Pydantic",
        summary="Обновление ускоряет сериализацию JSON в асинхронных веб-приложениях.",
        published_at=now,
        url="https://vc.ru/dev/8888-fastapi-release",
        keywords=[],
    )
    assert different is not None


async def test_fetch_rss_feed_rejects_oversized_response(monkeypatch) -> None:
    """Проверяет, что слишком большой RSS-ответ отклоняется без переполнения памяти."""
    from contextlib import asynccontextmanager

    import httpx
    import pytest

    from app.news_parser.sites import RSSResponseTooLargeError, fetch_rss_feed

    # Временно снижаем лимит с 5 МБ до 100 байт, чтобы проверить защиту на маленьком примере.
    monkeypatch.setattr("app.news_parser.sites.MAX_RSS_RESPONSE_BYTES", 100)

    # Имитируем потоковый HTTP-ответ (client.stream), который отдаёт данные частями (чанками)
    # без заголовка Content-Length и превышает наш лимит в 100 байт.
    class _FakeLargeStreamResponse:
        headers: dict[str, str] = {}
        encoding = "utf-8"

        def raise_for_status(self) -> None:
            pass

        async def aiter_bytes(self):
            yield b"x" * 60
            yield b"x" * 60

    @asynccontextmanager
    async def _fake_stream(self, method: str, url: str, **kwargs):
        yield _FakeLargeStreamResponse()

    monkeypatch.setattr(httpx.AsyncClient, "stream", _fake_stream)

    with pytest.raises(RSSResponseTooLargeError):
        await fetch_rss_feed("https://example.com/huge-feed.xml", max_retries=3)
