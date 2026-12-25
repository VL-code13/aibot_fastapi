"""Тесты модуля публикации в Telegram, цепочки фоновых задач Celery и очистки БД по TTL."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telethon.errors import RPCError

from app.config import settings
from app.models import NewsItem, Post, PostStatus
from app.news_parser.service import create_news_if_new
from app.tasks import (
    _run_cleanup_old_records,
    collect_sites_task,
    collect_telegram_task,
    generate_post_task,
    publish_post_task,
)
from app.telegram.publisher import publish_post_to_telegram


class FakePublisherClient:
    """Имитация клиента Telethon (Stub/Fake) для тестирования без реальной сети."""

    def __init__(self, fail: bool = False) -> None:
        self.sent_messages: list[tuple[str, str]] = []
        self.fail = fail

    async def send_message(self, entity: str, text: str) -> None:
        """Сохраняет отправленное сообщение или имитирует сбой Telegram API."""
        if self.fail:
            raise RPCError(request=None, message="CHAT_WRITE_FORBIDDEN")
        self.sent_messages.append((entity, text))


async def test_publish_post_lifecycle_and_idempotency(db_session: AsyncSession) -> None:
    """Проверка публикации, защиты от дублирующей отправки (идемпотентности) и ошибок API."""
    news = NewsItem(
        content_hash="f" * 64,
        title="Релиз Celery 5.5",
        url="https://example.com/celery",
        summary="Новые возможности планировщика",
        source="Habr",
        published_at=datetime.now(UTC),
    )
    db_session.add(news)
    await db_session.commit()

    post = Post(
        news_id=news.id,
        generated_text="⚡ Вышел Celery 5.5! Оцените новые фичи!",
        status=PostStatus.GENERATED,
    )
    db_session.add(post)
    await db_session.commit()

    # 1. Успешная публикация: статус переходит в PUBLISHED, фиксируется время отправки.
    tg_client = FakePublisherClient()
    published = await publish_post_to_telegram(
        db=db_session,
        post=post,
        client=tg_client,
        target_channel="@test_channel",
    )
    assert published.status == PostStatus.PUBLISHED
    assert published.published_at is not None
    assert tg_client.sent_messages == [("@test_channel", post.generated_text)]

    # 2. Повторный вызов (имитация ретрая Celery при task_acks_late=True) не отправляет дубль.
    await publish_post_to_telegram(
        db=db_session,
        post=published,
        client=tg_client,
        target_channel="@test_channel",
    )
    assert len(tg_client.sent_messages) == 1

    # 3. Ошибка Telegram API -> статус FAILED и сохранение причины в error_message для аудита.
    broken_post = Post(
        news_id=news.id,
        generated_text="Пост для проверки ошибки",
        status=PostStatus.GENERATED,
    )
    db_session.add(broken_post)
    await db_session.commit()

    err_client = FakePublisherClient(fail=True)
    failed = await publish_post_to_telegram(
        db=db_session,
        post=broken_post,
        client=err_client,
        target_channel="@test_channel",
    )
    assert failed.status == PostStatus.FAILED
    assert failed.error_message is not None
    assert "CHAT_WRITE_FORBIDDEN" in failed.error_message


def test_celery_tasks_pipeline_chaining(monkeypatch) -> None:
    """Проверка раздельного сбора и построения цепочек chain(generate -> publish)."""
    scheduled_pipelines: list[tuple[tuple, bool]] = []

    class FakeChain:
        """Заглушка для celery.chain: фиксирует состав шагов и факт вызова apply_async()."""

        def __init__(self, *tasks) -> None:
            self.tasks = tasks

        def apply_async(self) -> None:
            """Имитирует отправку цепочки задач в брокер RabbitMQ."""
            scheduled_pipelines.append((self.tasks, True))

    async def _fake_collect_sites() -> list[str]:
        return ["site-uuid-1", "site-uuid-2"]

    async def _fake_collect_tg() -> list[str]:
        return ["tg-uuid-1"]

    async def _fake_generate(news_id: str) -> int | None:
        return 101 if news_id == "site-uuid-1" else None

    async def _fake_publish(post_id: int | None) -> dict[str, int | str | None]:
        if post_id is None:
            return {"post_id": None, "status": "skipped"}
        return {"post_id": post_id, "status": "published"}

    # Подменяем внутренние async-обработчики БД и конструктор цепочек chain.
    monkeypatch.setattr("app.tasks._run_collect_sites", _fake_collect_sites)
    monkeypatch.setattr("app.tasks._run_collect_telegram", _fake_collect_tg)
    monkeypatch.setattr("app.tasks._run_generate_post", _fake_generate)
    monkeypatch.setattr("app.tasks._run_publish_post", _fake_publish)
    monkeypatch.setattr("app.tasks.chain", FakeChain)

    # 1. Сбор сайтов (очередь default) ставит 2 независимые цепочки в брокер.
    sites_res = collect_sites_task()
    assert sites_res == ["site-uuid-1", "site-uuid-2"]
    assert len(scheduled_pipelines) == 2

    # 2. Сбор Telegram (очередь collect_telegram) ставит ещё 1 цепочку.
    tg_res = collect_telegram_task()
    assert tg_res == ["tg-uuid-1"]
    assert len(scheduled_pipelines) == 3

    # Проверяем, что каждая цепочка состоит ровно из двух шагов: generate -> publish.
    first_chain_tasks, was_dispatched = scheduled_pipelines[0]
    assert was_dispatched is True
    assert first_chain_tasks[0].task == "app.tasks.generate_post_task"
    assert first_chain_tasks[0].args == ("site-uuid-1",)
    assert first_chain_tasks[1].task == "app.tasks.publish_post_task"

    # 3. Проверяем контракт передачи данных между этапами цепочки.
    assert generate_post_task("site-uuid-1") == 101
    assert generate_post_task("site-uuid-2") is None
    assert publish_post_task(101) == {"post_id": 101, "status": "published"}
    assert publish_post_task(None) == {"post_id": None, "status": "skipped"}


async def test_cleanup_old_records_and_ttl_freshness_filter(
    db_session: AsyncSession,
    monkeypatch,
) -> None:
    """Проверяет удаление записей старше DEDUP_TTL_DAYS и фильтр свежести при парсинге."""
    # Устанавливаем время жизни записей в 1 сутки для проверки политики ретеншна.
    monkeypatch.setattr(settings, "DEDUP_TTL_DAYS", 1)
    now = datetime.now(UTC)

    # 1. Устаревшая новость (создана 2 дня назад) — должна быть удалена вместе со своим постом.
    old_news = NewsItem(
        content_hash="1" * 64,
        title="Старая новость",
        summary="Описание старой новости",
        source="Habr",
        published_at=now - timedelta(days=2),
        created_at=now - timedelta(days=2),
    )
    # 2. Свежая новость (создана 2 часа назад) — должна остаться в базе.
    fresh_news = NewsItem(
        content_hash="2" * 64,
        title="Свежая новость",
        summary="Описание свежей новости",
        source="Habr",
        published_at=now - timedelta(hours=2),
        created_at=now - timedelta(hours=2),
    )
    db_session.add_all([old_news, fresh_news])
    await db_session.commit()

    old_post = Post(news_id=old_news.id, generated_text="Старый пост", status=PostStatus.PUBLISHED)
    fresh_post = Post(
        news_id=fresh_news.id, generated_text="Свежий пост", status=PostStatus.GENERATED
    )
    db_session.add_all([old_post, fresh_post])
    await db_session.commit()

    # Подменяем _task_db_session, чтобы фоновая задача работала поверх тестовой БД в памяти.
    @asynccontextmanager
    async def _fake_task_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    monkeypatch.setattr("app.tasks._task_db_session", _fake_task_session)

    stats = await _run_cleanup_old_records()
    assert stats == {"deleted_posts": 1, "deleted_news": 1}

    # Убеждаемся, что в обеих таблицах остались только свежие записи.
    remaining_news = (await db_session.execute(select(NewsItem))).scalars().all()
    remaining_posts = (await db_session.execute(select(Post))).scalars().all()
    assert [n.id for n in remaining_news] == [fresh_news.id]
    assert [p.id for p in remaining_posts] == [fresh_post.id]

    # 3. Защита от повторного сбора после очистки: статья старше 24 часов отбрасывается парсером.
    stale_item = await create_news_if_new(
        db_session,
        source_name="Habr",
        title="Повторно пришедшая старая статья",
        summary="Текст",
        published_at=now - timedelta(hours=25),
        keywords=[],
    )
    assert stale_item is None


async def test_publish_post_rate_limit_preserves_generated_status(
    db_session: AsyncSession,
    monkeypatch,
) -> None:
    """При HTTP 429 пост не переводится в FAILED, а поднимается TelegramRateLimitError."""
    import httpx
    import pytest

    from app.telegram.publisher import TelegramRateLimitError

    news = NewsItem(
        content_hash="e" * 64,
        title="Тест лимитов Telegram",
        url="https://example.com/rate-limit",
        summary="Проверка обработки HTTP 429",
        source="Habr",
        published_at=datetime.now(UTC),
    )
    db_session.add(news)
    await db_session.commit()

    post = Post(
        news_id=news.id,
        generated_text="Пост для проверки HTTP 429 Retry-After",
        status=PostStatus.GENERATED,
    )
    db_session.add(post)
    await db_session.commit()

    monkeypatch.setattr(settings, "TELEGRAM_DRY_RUN", False)
    monkeypatch.setattr(settings, "TG_BOT_TOKEN", "123456:TEST_TOKEN")

    class _RateLimitedAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self) -> "_RateLimitedAsyncClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def post(self, url: str, **kwargs) -> httpx.Response:
            return httpx.Response(
                status_code=429,
                json={"ok": False, "parameters": {"retry_after": 12}},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", _RateLimitedAsyncClient)

    with pytest.raises(TelegramRateLimitError) as exc_info:
        await publish_post_to_telegram(db=db_session, post=post, target_channel="@test_channel")

    assert exc_info.value.retry_after == 12
    await db_session.refresh(post)
    # Статус должен остаться GENERATED, чтобы отложенный ретрай Celery смог его доотправить
    assert post.status == PostStatus.GENERATED


def test_publish_post_task_retries_on_rate_limit(monkeypatch) -> None:
    """Проверяет, что Celery-задача откладывает публикацию на retry_after + 1 секунд."""
    import pytest
    from celery.exceptions import Retry

    from app.telegram.publisher import TelegramRateLimitError

    async def _fake_publish_rate_limited(post_id: int | None) -> dict[str, int | str | None]:
        raise TelegramRateLimitError(retry_after=9)

    monkeypatch.setattr("app.tasks._run_publish_post", _fake_publish_rate_limited)

    retry_calls: list[int] = []

    def _fake_retry(*, exc: Exception, countdown: int) -> None:
        retry_calls.append(countdown)
        raise Retry(exc=exc, when=countdown)

    monkeypatch.setattr(publish_post_task, "retry", _fake_retry)

    with pytest.raises(Retry):
        publish_post_task(55)

    assert retry_calls == [10]


async def test_publish_post_atomic_claim_prevents_double_send(
    db_session: AsyncSession,
    monkeypatch,
) -> None:
    """Проверяет, что повторный/параллельный вызов не отправляет пост дважды."""
    from datetime import UTC, datetime

    from app.config import settings
    from app.models import NewsItem, Post, PostStatus
    from app.telegram.publisher import _claim_post_for_publishing, publish_post_to_telegram

    monkeypatch.setattr(settings, "TELEGRAM_DRY_RUN", False)

    news = NewsItem(
        content_hash="1" * 64,
        title="Тест атомарного захвата",
        url="https://example.com/atomic",
        summary="Проверка блокировки воркера",
        source="Habr",
        published_at=datetime.now(UTC),
    )
    db_session.add(news)
    await db_session.commit()

    post = Post(
        news_id=news.id,
        generated_text="Пост для проверки атомарного статуса PUBLISHING",
        status=PostStatus.GENERATED,
    )
    db_session.add(post)
    await db_session.commit()

    tg_client = FakePublisherClient()

    # Первый вызов атомарно захватывает пост и отправляет сообщение.
    first = await publish_post_to_telegram(
        db=db_session,
        post=post,
        client=tg_client,
        target_channel="@test_channel",
    )
    assert first.status == PostStatus.PUBLISHED
    assert len(tg_client.sent_messages) == 1

    # Второй воркер не может повторно захватить уже опубликованный пост:
    # атомарный UPDATE ... WHERE status = GENERATED вернёт False.
    claimed_again = await _claim_post_for_publishing(db_session, post.id)
    assert claimed_again is False
    assert len(tg_client.sent_messages) == 1


async def test_publish_post_dry_run_does_not_mark_published(
    db_session: AsyncSession,
    monkeypatch,
) -> None:
    """Проверяет, что при TELEGRAM_DRY_RUN пост остаётся GENERATED, а published_at пуст."""
    from datetime import UTC, datetime

    from app.config import settings
    from app.models import NewsItem, Post, PostStatus
    from app.telegram.publisher import publish_post_to_telegram

    monkeypatch.setattr(settings, "TELEGRAM_DRY_RUN", True)

    news = NewsItem(
        content_hash="2" * 64,
        title="Тест DRY RUN",
        url="https://example.com/dry-run",
        summary="Проверка тестового прогона",
        source="Habr",
        published_at=datetime.now(UTC),
    )
    db_session.add(news)
    await db_session.commit()

    post = Post(
        news_id=news.id,
        generated_text="Пост для тестового прогона DRY RUN",
        status=PostStatus.GENERATED,
    )
    db_session.add(post)
    await db_session.commit()

    tg_client = FakePublisherClient()
    result = await publish_post_to_telegram(
        db=db_session,
        post=post,
        client=tg_client,
        target_channel="@test_channel",
    )

    assert result.status == PostStatus.GENERATED
    assert result.published_at is None
    assert tg_client.sent_messages == []
