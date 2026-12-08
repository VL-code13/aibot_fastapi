"""Тесты модуля публикации в Telegram и цепочки фоновых задач Celery."""

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession
from telethon.errors import RPCError

from app.models import NewsItem, Post, PostStatus
from app.tasks import collect_news_task, generate_post_task, publish_post_task
from app.telegram.publisher import publish_post_to_telegram


class FakePublisherClient:
    """Имитация клиента Telethon для тестирования отправки сообщений."""

    def __init__(self, fail: bool = False) -> None:
        self.sent_messages: list[tuple[str, str]] = []
        self.fail = fail

    async def send_message(self, entity: str, text: str) -> None:
        """Сохраняет отправленное сообщение или имитирует сбой Telegram API."""
        if self.fail:
            raise RPCError(request=None, message="CHAT_WRITE_FORBIDDEN")
        self.sent_messages.append((entity, text))


async def test_publish_post_lifecycle_and_idempotency(db_session: AsyncSession):
    """Проверка публикации, защиты от дублирующей отправки и обработки ошибок Telegram."""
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

    # 1. Успешная публикация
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

    # 2. Повторный вызов для уже опубликованного поста не отправляет дубль
    await publish_post_to_telegram(
        db=db_session,
        post=published,
        client=tg_client,
        target_channel="@test_channel",
    )
    assert len(tg_client.sent_messages) == 1

    # 3. Ошибка Telegram API -> статус FAILED и заполненный error_message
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


def test_celery_tasks_pipeline_chaining(monkeypatch):
    """Проверка цепочки постановки задач: сбор -> генерация -> публикация."""
    queued_generate: list[str] = []
    queued_publish: list[int] = []

    async def _fake_collect() -> list[str]:
        return ["news-uuid-1", "news-uuid-2"]

    async def _fake_generate(news_id: str) -> int | None:
        return 101 if news_id == "news-uuid-1" else None

    async def _fake_publish(post_id: int) -> str:
        return "published"

    monkeypatch.setattr("app.tasks._run_collect_news", _fake_collect)
    monkeypatch.setattr("app.tasks._run_generate_post", _fake_generate)
    monkeypatch.setattr("app.tasks._run_publish_post", _fake_publish)
    monkeypatch.setattr(generate_post_task, "delay", queued_generate.append)
    monkeypatch.setattr(publish_post_task, "delay", queued_publish.append)

    collect_res = collect_news_task()
    assert collect_res == {"collected": 2}
    assert queued_generate == ["news-uuid-1", "news-uuid-2"]

    gen_res = generate_post_task("news-uuid-1")
    assert gen_res == {"news_id": "news-uuid-1", "post_id": 101}
    assert queued_publish == [101]

    pub_res = publish_post_task(101)
    assert pub_res == {"post_id": 101, "status": "published"}
