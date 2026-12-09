"""Тесты модуля публикации в Telegram и цепочки фоновых задач Celery."""

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession
from telethon.errors import RPCError

from app.models import NewsItem, Post, PostStatus
from app.tasks import (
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

    # 1. Успешная публикация: статус переходит в PUBLISHED, фиксируется время.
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

    # 2. Повторный вызов (имитация ретрая при task_acks_late=True) не отправляет дубль.
    await publish_post_to_telegram(
        db=db_session,
        post=published,
        client=tg_client,
        target_channel="@test_channel",
    )
    assert len(tg_client.sent_messages) == 1

    # 3. Ошибка Telegram API -> статус FAILED и сохранение причины в error_message.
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

    # 1. Сбор сайтов (очередь default) ставит 2 цепочки в брокер.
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
