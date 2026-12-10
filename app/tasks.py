"""Фоновые задачи Celery: раздельный сбор новостей, AI-генерация, публикация и очистка БД."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from celery import chain
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.generator import generate_post_for_news
from app.ai.openai_client import OpenAIGeneratorClient
from app.config import settings
from app.models import NewsItem, Post, PostStatus
from app.news_parser.sites import parse_site_sources
from app.news_parser.telegram import parse_telegram_sources
from app.telegram.publisher import publish_post_to_telegram
from celery_worker import celery_app

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _task_db_session() -> AsyncIterator[AsyncSession]:
    """Создаёт изолированный пул БД на время одного вызова asyncio.run().

    Воркер Celery синхронный и на каждую задачу поднимает новый event loop.
    Глобальный engine из app.database привязан к loop FastAPI, поэтому внутри задач
    создаём локальный движок и гарантированно закрываем его в блоке finally.
    """
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _run_collect_sites() -> list[str]:
    """Собирает новости только с активных RSS-сайтов (очередь default)."""
    async with _task_db_session() as db:
        items = await parse_site_sources(db)
        new_ids = [item.id for item in items]
        logger.info("Собрано новых новостей с сайтов: %d", len(new_ids))
        return new_ids


async def _run_collect_telegram() -> list[str]:
    """Собирает новости только из активных Telegram-каналов (очередь collect_telegram)."""
    async with _task_db_session() as db:
        items = await parse_telegram_sources(db)
        new_ids = [item.id for item in items]
        logger.info("Собрано новых новостей из Telegram: %d", len(new_ids))
        return new_ids


async def _run_generate_post(news_id: str) -> int | None:
    """Генерирует AI-пост для новости и возвращает ID поста (или None при сбое/дубле)."""
    async with _task_db_session() as db:
        # Идемпотентность при task_acks_late=True: при повторе задачи не тратим токены OpenAI.
        existing = await db.execute(
            select(Post).where(Post.news_id == news_id, Post.status != PostStatus.FAILED)
        )
        existing_post = existing.scalar_one_or_none()
        if existing_post is not None:
            return existing_post.id

        news = await db.get(NewsItem, news_id)
        if not news:
            logger.warning("Новость id=%s не найдена для генерации.", news_id)
            return None

        post = await generate_post_for_news(
            db=db,
            news=news,
            ai_client=OpenAIGeneratorClient(),
        )
        return post.id if post.status == PostStatus.GENERATED else None


async def _run_publish_post(post_id: int | None) -> dict[str, int | str | None]:
    """Публикует пост в Telegram-канал; пропускает шаг, если генерация вернула None."""
    if post_id is None:
        return {"post_id": None, "status": "skipped"}

    async with _task_db_session() as db:
        post = await db.get(Post, post_id)
        if not post:
            logger.warning("Пост id=%s не найден для публикации.", post_id)
            return {"post_id": post_id, "status": "not_found"}

        updated = await publish_post_to_telegram(db=db, post=post)
        return {"post_id": post_id, "status": updated.status.value}


async def _run_cleanup_old_records() -> dict[str, int]:
    """Удаляет посты и новости старше settings.DEDUP_TTL_DAYS дней."""
    cutoff = datetime.now(UTC) - timedelta(days=settings.DEDUP_TTL_DAYS)
    async with _task_db_session() as db:
        # Находим ID устаревших новостей, чтобы сначала удалить зависимые записи из posts
        # и не нарушить ограничение внешнего ключа (ForeignKey posts.news_id -> news_items.id).
        old_news_subquery = select(NewsItem.id).where(NewsItem.created_at < cutoff)

        deleted_posts_res = await db.execute(
            delete(Post).where(Post.news_id.in_(old_news_subquery))
        )
        deleted_news_res = await db.execute(delete(NewsItem).where(NewsItem.created_at < cutoff))
        await db.commit()

        deleted_posts = deleted_posts_res.rowcount or 0
        deleted_news = deleted_news_res.rowcount or 0
        logger.info(
            "Очистка БД (TTL=%d дн.): удалено постов=%d, новостей=%d",
            settings.DEDUP_TTL_DAYS,
            deleted_posts,
            deleted_news,
        )
        return {"deleted_posts": deleted_posts, "deleted_news": deleted_news}


# --- Публичные задачи Celery (точки входа для Beat и очередей RabbitMQ) ---


@celery_app.task(name="app.tasks.collect_sites_task")
def collect_sites_task() -> list[str]:
    """Очередь default: парсит RSS-сайты и запускает цепочки генерация -> публикация."""
    new_ids = asyncio.run(_run_collect_sites())
    for news_id in new_ids:
        # Паттерн Pipeline (chain): результат generate_post_task (post_id: int | None)
        # автоматически передаётся первым аргументом в publish_post_task.
        chain(generate_post_task.s(news_id), publish_post_task.s()).apply_async()
    return new_ids


@celery_app.task(name="app.tasks.collect_telegram_task")
def collect_telegram_task() -> list[str]:
    """Очередь collect_telegram (concurrency=1): читает TG-каналы без блокировки сессии."""
    new_ids = asyncio.run(_run_collect_telegram())
    for news_id in new_ids:
        chain(generate_post_task.s(news_id), publish_post_task.s()).apply_async()
    return new_ids


@celery_app.task(name="app.tasks.generate_post_task")
def generate_post_task(news_id: str) -> int | None:
    """Этап 2 цепочки: генерация текста через OpenAI. Возвращает post_id для следующего шага."""
    return asyncio.run(_run_generate_post(news_id))


@celery_app.task(name="app.tasks.publish_post_task")
def publish_post_task(post_id: int | None) -> dict[str, int | str | None]:
    """Этап 3 цепочки: отправка поста в Telegram-канал по полученному post_id."""
    return asyncio.run(_run_publish_post(post_id))


@celery_app.task(name="app.tasks.cleanup_old_records_task")
def cleanup_old_records_task() -> dict[str, int]:
    """Периодическая задача очистки БД от устаревших новостей и постов по DEDUP_TTL_DAYS."""
    return asyncio.run(_run_cleanup_old_records())
