"""Тесты AI-поиска уникальных источников, RSS Auto-Discovery и итеративных сессий."""

import json

import feedparser
import httpx
from app.ai.source_discoverer import AISourceDiscoverer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.endpoints import get_source_discoverer
from app.main import app
from app.models import Source, SourceType, TopicProfile
from app.news_parser.rss_discovery import discover_rss_feed_url


class _MockDiscoveryLLM:
    """Мок клиента OpenAI для детерминированной выдачи кандидатов по раундам."""

    def __init__(self) -> None:
        self.calls: int = 0

    async def _create(self, **kwargs):
        self.calls += 1
        # В 1-м вызове отдаём 1 уже существующий в БД, 1 сломанный и 2 новых рабочих сайта.
        # Во 2-м вызове (при нажатии "Найти ещё N") отдаём следующую пару новых сайтов.
        if self.calls == 1:
            data = {
                "candidates": [
                    {
                        "name": "Existing Habr",
                        "url": "https://habr.com/ru/rss/all/",
                        "reason": "Уже в БД",
                    },
                    {
                        "name": "Broken Site",
                        "url": "https://broken.example.com",
                        "reason": "Нет RSS",
                    },
                    {
                        "name": "3DNews",
                        "url": "https://3dnews.ru/news/rss/",
                        "reason": "Крупный ИТ портал",
                    },
                    {
                        "name": "CNews",
                        "url": "https://www.cnews.ru/inc/rss/news.xml",
                        "reason": "ИТ новости",
                    },
                ]
            }
        else:
            data = {
                "candidates": [
                    {
                        "name": "3DNews",
                        "url": "https://3dnews.ru/news/rss/",
                        "reason": "Дубль",
                    },
                    {
                        "name": "OpenNET",
                        "url": "https://www.opennet.ru/opennews/opennews_all.rss",
                        "reason": "Linux и FOSS",
                    },
                    {
                        "name": "IXBT",
                        "url": "https://www.ixbt.com/export/news.rss",
                        "reason": "Железо и ИТ",
                    },
                ]
            }

        payload = json.dumps(data, ensure_ascii=False)

        class _Msg:
            content = payload

        class _Choice:
            message = _Msg()

        class _Resp:
            choices = [_Choice()]

        return _Resp()

    @property
    def chat(self):
        parent = self

        class _Completions:
            async def create(self, **kwargs):
                return await parent._create(**kwargs)

        class _Chat:
            completions = _Completions()

        return _Chat()


async def test_rss_auto_discovery_extracts_alternate_link(monkeypatch):
    """Проверяет извлечение RSS-ссылки из HTML главной страницы сайта."""
    sample_html = """
    <html>
      <head>
        <link rel="alternate" type="application/rss+xml" title="News RSS" href="/feed/rss.xml" />
      </head>
      <body><h1>Tech Portal</h1></body>
    </html>
    """

    async def _fake_html(url: str, timeout: float = 10.0) -> str | None:
        return sample_html

    async def _fake_rss(
        url: str,
        timeout: float = 15.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
    ):
        if url == "https://techportal.example.com/feed/rss.xml":
            return feedparser.parse(
                "<rss><channel><item><title>AI News</title></item></channel></rss>"
            )
        raise ValueError("Not a feed")

    monkeypatch.setattr("app.news_parser.rss_discovery._fetch_html_head_safe", _fake_html)
    monkeypatch.setattr("app.news_parser.rss_discovery.fetch_rss_feed", _fake_rss)

    discovered = await discover_rss_feed_url("https://techportal.example.com")
    assert discovered == "https://techportal.example.com/feed/rss.xml"


async def test_iterative_ai_source_discovery_and_commit(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch,
):
    """Проверяет полный цикл: поиск N уникальных -> выбор -> 'найти ещё N' без повторов."""
    profile = TopicProfile(name="ИТ Порталы")
    db_session.add(profile)
    await db_session.flush()

    # Добавляем один источник заранее, чтобы убедиться, что AI-поиск исключит его как дубль.
    existing = Source(
        profile_id=profile.id,
        type=SourceType.SITE,
        name="Habr",
        url="https://habr.com/ru/rss/all/",
    )
    db_session.add(existing)
    await db_session.commit()

    valid_feeds = {
        "https://habr.com/ru/rss/all/",
        "https://3dnews.ru/news/rss/",
        "https://www.cnews.ru/inc/rss/news.xml",
        "https://www.opennet.ru/opennews/opennews_all.rss",
        "https://www.ixbt.com/export/news.rss",
    }

    async def _fake_discover_rss(url: str, timeout: float = 10.0) -> str | None:
        return url if url in valid_feeds else None

    async def _fake_fetch_rss(
        url: str,
        timeout: float = 15.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
    ):
        return feedparser.parse("<rss><channel><item><title>Test</title></item></channel></rss>")

    monkeypatch.setattr("app.ai.source_discoverer.discover_rss_feed_url", _fake_discover_rss)
    monkeypatch.setattr("app.ai.source_discoverer.fetch_rss_feed", _fake_fetch_rss)

    fake_llm = _MockDiscoveryLLM()
    discoverer = AISourceDiscoverer(client=fake_llm)  # type: ignore[arg-type]
    app.dependency_overrides[get_source_discoverer] = lambda: discoverer

    try:
        # 1. Запрашиваем N=2 новых уникальных источника под описание
        resp1 = await client.post(
            "/api/sources/discover",
            json={
                "query": "Крупный ИТ новостной портал > 10 млн посещений в день",
                "type": "site",
                "limit": 2,
                "profile_id": profile.id,
            },
        )
        assert resp1.status_code == 200
        data1 = resp1.json()
        assert len(data1["candidates"]) == 2
        assert [c["name"] for c in data1["candidates"]] == ["3DNews", "CNews"]

        # 2. Выбираем только первый вариант (3DNews) и сохраняем в профиль
        commit_resp = await client.post(
            f"/api/sources/discover/{data1['session_id']}/commit",
            json={"selected_indices": [0], "collect_now": False},
        )
        assert commit_resp.status_code == 200
        assert len(commit_resp.json()["added_sources"]) == 1
        assert commit_resp.json()["added_sources"][0]["name"] == "3DNews"

        # 3. Просим подобрать ещё N=2 источника по тому же запросу (more=True)
        resp2 = await client.post(
            "/api/sources/discover",
            json={
                "session_id": data1["session_id"],
                "more": True,
            },
        )
        assert resp2.status_code == 200
        data2 = resp2.json()
        assert len(data2["candidates"]) == 2
        # 3DNews и CNews из первого раунда исключены, пришли 2 новых источника
        assert [c["name"] for c in data2["candidates"]] == ["OpenNET", "IXBT"]

        # Проверяем в БД, что у профиля теперь 2 источника (Habr + 3DNews)
        saved_res = await db_session.execute(select(Source).where(Source.profile_id == profile.id))
        assert len(list(saved_res.scalars().all())) == 2
    finally:
        app.dependency_overrides.pop(get_source_discoverer, None)
