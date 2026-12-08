"""Фоновые задачи Celery: сбор новостей, генерация постов и публикация в Telegram."""

import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.generator import generate_post_for_news
from app.config import settings
from app.models import NewsItem, Post, PostStatus
from app.news_parser.sites import parse_site_sources
from app.news_parser.telegram import parse_telegram_sources
from app.telegram.publisher import publish_post_to_telegram
from celery_worker import celery_app

logger = logging.getLogger(__name__)


async def _run_collect_news() -> list[str]:
    """Собирает новости из всех активных источников и возвращает ID новых записей."""
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as db:
            site_items = await parse_site_sources(db)
            tg_items = await parse_telegram_sources(db)
            new_ids = [item.id for item in (*site_items, *tg_items)]
            logger.info("Собрано новых новостей: %d", len(new_ids))
            return new_ids
    finally:
        await engine.dispose()


async def _run_generate_post(news_id: str) -> int | None:
    """Генерирует пост для указанной новости и возвращает ID созданного поста."""
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as db:
            news = await db.get(NewsItem, news_id)
            if not news:
                logger.warning("Новость id=%s не найдена для генерации.", news_id)
                return None
            post = await generate_post_for_news(db=db, news=news)
            return post.id if post.status == PostStatus.GENERATED else None
    finally:
        await engine.dispose()


async def _run_publish_post(post_id: int) -> str:
    """Публикует пост в Telegram и возвращает итоговый статус."""
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as db:
            post = await db.get(Post, post_id)
            if not post:
                logger.warning("Пост id=%s не найден для публикации.", post_id)
                return "not_found"
            updated = await publish_post_to_telegram(db=db, post=post)
            return str(updated.status)
    finally:
        await engine.dispose()


@celery_app.task(name="app.tasks.collect_news_task")
def collect_news_task() -> dict[str, int]:
    """Периодическая задача сбора новостей и постановки их в очередь генерации."""
    new_ids = asyncio.run(_run_collect_news())
    for news_id in new_ids:
        generate_post_task.delay(news_id)
    return {"collected": len(new_ids)}


@celery_app.task(name="app.tasks.generate_post_task")
def generate_post_task(news_id: str) -> dict[str, int | str | None]:
    """Задача генерации AI-поста с последующей постановкой на публикацию."""
    post_id = asyncio.run(_run_generate_post(news_id))
    if post_id is not None:
        publish_post_task.delay(post_id)
    return {"news_id": news_id, "post_id": post_id}


@celery_app.task(name="app.tasks.publish_post_task")
def publish_post_task(post_id: int) -> dict[str, int | str]:
    """Задача отправки сгенерированного поста в Telegram-канал."""
    status_str = asyncio.run(_run_publish_post(post_id))
    return {"post_id": post_id, "status": status_str}
