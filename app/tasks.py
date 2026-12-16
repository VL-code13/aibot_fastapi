"""Фоновые задачи Celery: сбор новостей, AI-генерация, публикация и очистка БД."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from celery import Task, chain
from celery.signals import worker_process_shutdown
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai.generator import generate_post_for_news
from app.ai.openai_client import OpenAIGeneratorClient
from app.config import settings
from app.models import NewsItem, Post, PostStatus
from app.news_parser.sites import parse_site_sources
from app.news_parser.telegram import parse_telegram_sources
from app.telegram.publisher import (
    TelegramRateLimitError,
    publish_post_to_telegram,
    send_post_for_moderation,
)
from celery_worker import celery_app

logger = logging.getLogger(__name__)

# Паттерн Worker-Scoped Event Loop:
# Вместо многократного вызова asyncio.run() (который закрывает цикл сразу после задачи и вызывает
# RuntimeError: Event loop is closed при фоновой очистке TLS-сокетов httpx/openai) храним один
# переиспользуемый event loop на каждый дочерний prefork-процесс воркера Celery.
_worker_loop: asyncio.AbstractEventLoop | None = None


def _get_worker_loop() -> asyncio.AbstractEventLoop:
    """Возвращает активный event loop процесса воркера или создаёт новый."""
    global _worker_loop
    if _worker_loop is None or _worker_loop.is_closed():
        _worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_worker_loop)
    return _worker_loop


def _run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """Выполняет корутину в постоянном цикле событий текущего процесса воркера."""
    return _get_worker_loop().run_until_complete(coro)


@worker_process_shutdown.connect
def _close_worker_loop(**_kwargs: Any) -> None:
    """Хук жизненного цикла Celery: закрывает event loop при остановке процесса воркера."""
    global _worker_loop
    if _worker_loop is not None and not _worker_loop.is_closed():
        _worker_loop.close()
        _worker_loop = None


@asynccontextmanager
async def _task_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Контекстный менеджер изолированной сессии БД для фоновой задачи.

    Изолирует пул соединений задачи от глобального engine FastAPI и гарантирует
    освобождение коннектов через engine.dispose() в блоке finally.
    """
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    try:
        async with session_factory() as db:
            yield db
    finally:
        await engine.dispose()


async def _run_collect_sites() -> list[str]:
    """Собирает новые статьи с RSS/веб-сайтов и возвращает список их UUID."""
    async with _task_db_session() as db:
        items = await parse_site_sources(db)
        new_ids = [item.id for item in items]
        logger.info("Собрано новых новостей с сайтов: %d", len(new_ids))
        return new_ids


async def _run_collect_telegram() -> list[str]:
    """Собирает новые посты из Telegram-каналов и возвращает список их UUID."""
    async with _task_db_session() as db:
        items = await parse_telegram_sources(db)
        new_ids = [item.id for item in items]
        logger.info("Собрано новых новостей из Telegram: %d", len(new_ids))
        return new_ids


async def _run_generate_post(news_id: str) -> int | None:
    """Генерирует AI-пост по UUID новости и возвращает ID поста при успехе."""
    async with _task_db_session() as db:
        news = await db.get(NewsItem, news_id)
        if not news:
            logger.warning("Новость id=%s не найдена для генерации.", news_id)
            return None

        ai_client = OpenAIGeneratorClient()
        post = await generate_post_for_news(db=db, news=news, ai_client=ai_client)
        return post.id if post.status == PostStatus.GENERATED else None


async def _run_publish_post(post_id: int | None) -> dict[str, int | str | None]:
    """Публикует готовый пост в Telegram-канал и возвращает итоговый статус."""
    if post_id is None:
        return {"post_id": None, "status": "skipped"}

    async with _task_db_session() as db:
        post = await db.get(Post, post_id)
        if not post:
            logger.warning("Пост id=%s не найден для публикации.", post_id)
            return {"post_id": post_id, "status": "not_found"}

        if settings.MODERATION_REQUIRED:
            sent = await send_post_for_moderation(db=db, post=post)
            return {
                "post_id": post_id,
                "status": "pending_moderation" if sent else "moderation_skipped",
            }

        updated = await publish_post_to_telegram(db=db, post=post)
        return {"post_id": post_id, "status": str(updated.status)}


async def _run_cleanup_old_records() -> dict[str, int]:
    """Удаляет устаревшие посты и новости старше окна DEDUP_TTL_DAYS.

    Порядок удаления важен из-за внешнего ключа FK (posts.news_id -> news_items.id):
    сначала удаляются дочерние записи Post, затем родительские NewsItem.
    """
    cutoff = datetime.now(UTC) - timedelta(days=settings.DEDUP_TTL_DAYS)
    async with _task_db_session() as db:
        select_subq = (
            NewsItem.__table__.select()
            .with_only_columns(NewsItem.id)
            .where(NewsItem.created_at < cutoff)
        )
        deleted_posts_res = await db.execute(delete(Post).where(Post.news_id.in_(select_subq)))
        deleted_news_res = await db.execute(delete(NewsItem).where(NewsItem.id.in_(select_subq)))
        await db.commit()

        deleted_posts = deleted_posts_res.rowcount or 0
        deleted_news = deleted_news_res.rowcount or 0
        logger.info(
            "Очистка БД по TTL (%d дн.): удалено постов=%d, новостей=%d",
            settings.DEDUP_TTL_DAYS,
            deleted_posts,
            deleted_news,
        )
        return {"deleted_posts": deleted_posts, "deleted_news": deleted_news}


@celery_app.task(name="app.tasks.collect_sites_task")
def collect_sites_task() -> list[str]:
    """Очередь default: парсит RSS-сайты и ставит конвейеры генерации/публикации."""
    new_ids = _run_async(_run_collect_sites())
    for news_id in new_ids:
        # Паттерн Pipes & Filters: выход generate_post_task (int | None) передаётся дальше
        chain(generate_post_task.s(news_id), publish_post_task.s()).apply_async()
    return new_ids


@celery_app.task(name="app.tasks.collect_telegram_task")
def collect_telegram_task() -> list[str]:
    """Очередь collect_telegram (concurrency=1): читает TG-каналы без блокировки сессии."""
    new_ids = _run_async(_run_collect_telegram())
    for news_id in new_ids:
        chain(generate_post_task.s(news_id), publish_post_task.s()).apply_async()
    return new_ids


@celery_app.task(name="app.tasks.generate_post_task")
def generate_post_task(news_id: str) -> int | None:
    """Звено 1 цепочки: генерирует пост и возвращает его ID для следующего шага."""
    return _run_async(_run_generate_post(news_id))


# Профилактика флуда (Token Bucket в Celery): не более 15 публикаций в минуту,
# что безопасно укладывается в лимит Telegram (~20 сообщений/мин на один канал).
# bind=True передаёт экземпляр задачи (self), чтобы при получении HTTP 429 (Retry-After)
# отложить повторную отправку через self.retry(countdown=...), не теряя пост.
@celery_app.task(
    name="app.tasks.publish_post_task",
    bind=True,
    rate_limit="15/m",
    max_retries=3,
)
def publish_post_task(self: Task, post_id: int | None) -> dict[str, int | str | None]:
    """Звено 2 цепочки: публикует пост с защитой от флуд-лимитов Telegram API."""
    try:
        return _run_async(_run_publish_post(post_id))
    except TelegramRateLimitError as exc:
        logger.warning(
            "Достигнут rate limit Telegram для post_id=%s. Повтор через %d сек.",
            post_id,
            exc.retry_after + 1,
        )
        raise self.retry(exc=exc, countdown=exc.retry_after + 1) from exc


@celery_app.task(name="app.tasks.cleanup_old_records_task")
def cleanup_old_records_task() -> dict[str, int]:
    """Периодическая задача Celery Beat: очищает устаревшие данные по политике TTL."""
    return _run_async(_run_cleanup_old_records())
