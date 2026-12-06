"""Тесты утилит дедупликации и асинхронного RSS-парсера сайтов."""

import feedparser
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
        <pubDate>Mon, 01 Dec 2026 12:00:00 GMT</pubDate>
    </item>
    <item>
        <title>Рецепт домашнего борща</title>
        <link>https://habr.com/ru/articles/1002/</link>
        <description>Пошаговое руководство по кулинарии.</description>
        <pubDate>Mon, 01 Dec 2026 11:00:00 GMT</pubDate>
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
