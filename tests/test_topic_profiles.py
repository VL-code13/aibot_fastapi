"""Тесты тематических пресетов (TopicProfile), стоп-слов и маршрутизации источников."""

from datetime import UTC, datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.generator import generate_post_for_news
from app.ai.openai_client import OpenAIGeneratorClient
from app.models import Keyword, Source, SourceType, TopicProfile
from app.news_parser.service import create_news_if_new, resolve_source_filter_rules


class _CaptureOpenAI:
    """Мок клиента OpenAI, запоминающий переданный system-промпт."""

    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.last_system_prompt: str = ""

    async def _create(self, **kwargs):
        messages = kwargs.get("messages", [])
        if messages:
            self.last_system_prompt = messages[0].get("content", "")

        class _Msg:
            content = self.reply_text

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


async def test_presets_crud_and_shared_source_urls(client: httpx.AsyncClient):
    """Проверка создания пресетов и привязки одного URL к двум разным профилям."""
    kw1 = await client.post("/api/keywords/", json={"word": "python"})
    kw2 = await client.post("/api/keywords/", json={"word": "финансы"})
    assert kw1.status_code == 201 and kw2.status_code == 201

    p1 = await client.post(
        "/api/presets/",
        json={
            "name": "ИТ и AI",
            "keyword_ids": [kw1.json()["id"]],
            "exclude_keywords": ["Вакансия", "Вебинар"],
            "hashtag": "#AI",
        },
    )
    p2 = await client.post(
        "/api/presets/",
        json={
            "name": "Экономика",
            "keyword_ids": [kw2.json()["id"]],
        },
    )
    assert p1.status_code == 201 and p2.status_code == 201
    p1_data = p1.json()
    assert p1_data["exclude_keywords"] == ["вакансия", "вебинар"]

    # Один и тот же RSS-портал можно добавить в два разных профиля, но не дважды в один.
    src_it = await client.post(
        "/api/sources/",
        json={
            "profile_id": p1_data["id"],
            "type": "site",
            "name": "РБК ИТ",
            "url": "https://example.com/rss",
        },
    )
    src_fin = await client.post(
        "/api/sources/",
        json={
            "profile_id": p2.json()["id"],
            "type": "site",
            "name": "РБК Финансы",
            "url": "https://example.com/rss",
        },
    )
    dup_it = await client.post(
        "/api/sources/",
        json={
            "profile_id": p1_data["id"],
            "type": "site",
            "name": "РБК Дубль",
            "url": "https://example.com/rss",
        },
    )
    assert src_it.status_code == 201
    assert src_fin.status_code == 201
    assert dup_it.status_code == 409


async def test_stop_words_and_profile_generation(db_session: AsyncSession):
    """Проверка фильтра стоп-слов пресета и применения custom_prompt + hashtag при генерации."""
    kw = Keyword(word="fastapi")
    db_session.add(kw)
    await db_session.flush()

    profile = TopicProfile(
        name="Backend",
        exclude_keywords=["вакансия", "стажировка"],
        hashtag="#Backend",
        custom_prompt="Пиши строго как архитектор высоконагруженных систем.",
        keywords=[kw],
    )
    db_session.add(profile)
    await db_session.flush()

    source = Source(
        profile_id=profile.id,
        type=SourceType.SITE,
        name="Habr",
        url="https://habr.com/ru/rss/all/",
    )
    db_session.add(source)
    await db_session.commit()
    await db_session.refresh(source)

    rules = resolve_source_filter_rules(source, fallback_keywords=[])
    assert rules is not None
    keywords, exclude_keywords, profile_id = rules

    # 1. Новость со стоп-словом "вакансия" отсекается, несмотря на наличие слова "fastapi".
    spam_news = await create_news_if_new(
        db_session,
        source_name=source.name,
        title="Открыта вакансия Python FastAPI разработчика",
        summary="Ищем мидла в команду",
        published_at=datetime.now(UTC),
        url="https://habr.com/ru/articles/1/",
        keywords=keywords,
        exclude_keywords=exclude_keywords,
        profile_id=profile_id,
    )
    assert spam_news is None

    # 2. Релевантная статья проходит фильтр и получает profile_id.
    valid_news = await create_news_if_new(
        db_session,
        source_name=source.name,
        title="Вышел релиз FastAPI 0.120 с ускорением валидации",
        summary="Подробности нового релиза фреймворка",
        published_at=datetime.now(UTC),
        url="https://habr.com/ru/articles/2/",
        keywords=keywords,
        exclude_keywords=exclude_keywords,
        profile_id=profile_id,
    )
    assert valid_news is not None
    assert valid_news.profile_id == profile.id
    await db_session.commit()

    # 3. Генерация применяет custom_prompt профиля и добавляет хэштег #Backend.
    fake_api = _CaptureOpenAI(reply_text="Новый релиз FastAPI заметно ускорил работу API.")
    ai_client = OpenAIGeneratorClient(client=fake_api)  # type: ignore[arg-type]
    post = await generate_post_for_news(db=db_session, news=valid_news, ai_client=ai_client)

    assert "архитектор высоконагруженных систем" in fake_api.last_system_prompt
    assert post.generated_text.endswith("#Backend")
