"""Тесты конфигурации приложения и ORM-моделей базы данных."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.models import Keyword, NewsItem, Post, PostStatus, Source, SourceType


def test_settings_defaults_and_types():
    """Проверка корректности типов и значений по умолчанию в Settings."""
    cfg = Settings(_env_file=None)
    assert isinstance(cfg.TG_API_ID, int)
    assert cfg.OPENAI_MODEL == "gpt-4o-mini"
    assert cfg.DATABASE_URL.startswith("postgresql+asyncpg://")


async def test_create_source_and_unique_url(db_session: AsyncSession):
    """Проверка создания источника и блокировки дублей пары (profile_id, url)."""
    from app.models import TopicProfile

    profile = TopicProfile(name="Python")
    db_session.add(profile)
    await db_session.commit()
    await db_session.refresh(profile)

    source = Source(
        profile_id=profile.id,
        type=SourceType.SITE,
        name="Habr Python",
        url="https://habr.com/ru/rss/hubs/python/articles/",
    )
    db_session.add(source)
    await db_session.commit()
    await db_session.refresh(source)

    assert source.id is not None
    assert source.enabled is True
    assert source.type == SourceType.SITE

    # Попытка добавить второй источник с тем же URL в тот же профиль вызовет IntegrityError
    duplicate = Source(
        profile_id=profile.id,
        type=SourceType.SITE,
        name="Habr Duplicate",
        url="https://habr.com/ru/rss/hubs/python/articles/",
    )
    db_session.add(duplicate)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_create_keyword_and_unique_word(db_session: AsyncSession):
    """Проверка сохранения ключевого слова и уникальности word."""
    kw = Keyword(word="fastapi")
    db_session.add(kw)
    await db_session.commit()
    await db_session.refresh(kw)

    assert kw.id is not None
    assert kw.word == "fastapi"

    db_session.add(Keyword(word="fastapi"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_news_item_uuid_and_deduplication(db_session: AsyncSession):
    """Проверка автогенерации UUID и защиты от дублей по content_hash."""
    now = datetime.now(UTC)
    news = NewsItem(
        content_hash="a" * 64,
        title="Вышел FastAPI 0.165",
        url="https://example.com/news/1",
        summary="Краткое описание релиза",
        source="Habr",
        published_at=now,
    )
    db_session.add(news)
    await db_session.commit()
    await db_session.refresh(news)

    # Проверяем, что id сгенерирован как валидный UUID4
    parsed_uuid = uuid.UUID(news.id)
    assert str(parsed_uuid) == news.id
    assert news.raw_text is None

    # Дубликат с тем же content_hash должен отклоняться базой
    duplicate_news = NewsItem(
        content_hash="a" * 64,
        title="Вышел FastAPI 0.165 (копия)",
        url="https://example.com/news/1-copy",
        summary="Краткое описание",
        source="Habr",
        published_at=now,
    )
    db_session.add(duplicate_news)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_post_relationship_and_default_status(db_session: AsyncSession):
    """Проверка связи Post -> NewsItem и статуса по умолчанию (NEW)."""
    news = NewsItem(
        content_hash="b" * 64,
        title="Релиз Python 3.13",
        summary="Обзор новых возможностей",
        source="@python_news",
        published_at=datetime.now(UTC),
        raw_text="Исходный текст поста из Telegram",
    )
    db_session.add(news)
    await db_session.commit()

    post = Post(
        news_id=news.id,
        generated_text="🚀 Вышел Python 3.13! Читайте главные фичи...",
    )
    db_session.add(post)
    await db_session.commit()
    await db_session.refresh(post)

    assert post.id is not None
    assert post.status == PostStatus.NEW
    assert post.published_at is None
    assert post.error_message is None

    # Проверяем обратную связь news.posts
    result = await db_session.execute(
        select(NewsItem).options(selectinload(NewsItem.posts)).where(NewsItem.id == news.id)
    )
    loaded_news = result.scalar_one()
    assert len(loaded_news.posts) == 1
    assert loaded_news.posts[0].generated_text == post.generated_text
