"""Тесты премодерации постов в Telegram-боте и управления рубриками через команды."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app import tasks as tasks_module
from app.config import settings
from app.models import NewsItem, Post, PostStatus
from app.tasks import _run_publish_post
from app.telegram import bot_listener
from app.telegram.bot_listener import handle_command, handle_moderation_callback


def _patch_sessions(monkeypatch, db_session: AsyncSession) -> None:
    """Перенаправляет фоновые сессии tasks и bot_listener в тестовую SQLite-сессию."""

    @asynccontextmanager
    async def _fake_session_ctx():
        yield db_session

    monkeypatch.setattr(bot_listener, "AsyncSessionLocal", _fake_session_ctx)
    monkeypatch.setattr(tasks_module, "_task_db_session", _fake_session_ctx)


async def test_moderation_flow_approve_and_reject(
    db_session: AsyncSession,
    monkeypatch,
):
    """Проверяет отложенную публикацию при MODERATION_REQUIRED=True и кнопки модерации."""
    _patch_sessions(monkeypatch, db_session)
    monkeypatch.setattr(settings, "TELEGRAM_DRY_RUN", True)
    monkeypatch.setattr(settings, "MODERATION_REQUIRED", True)

    news_1 = NewsItem(
        content_hash="hash_mod_1",
        title="Новость на одобрение",
        summary="Краткий текст 1.",
        source="Habr",
        published_at=datetime.now(UTC),
    )
    news_2 = NewsItem(
        content_hash="hash_mod_2",
        title="Новость на отклонение",
        summary="Краткий текст 2.",
        source="Habr",
        published_at=datetime.now(UTC),
    )
    db_session.add_all([news_1, news_2])
    await db_session.flush()

    post_1 = Post(
        news_id=news_1.id,
        generated_text="Готовый пост #1 для модерации",
        status=PostStatus.GENERATED,
    )
    post_2 = Post(
        news_id=news_2.id,
        generated_text="Готовый пост #2 для отклонения",
        status=PostStatus.GENERATED,
    )
    db_session.add_all([post_1, post_2])
    await db_session.commit()
    await db_session.refresh(post_1)
    await db_session.refresh(post_2)

    # При MODERATION_REQUIRED=True автозадача не должна публиковать пост сразу
    res = await _run_publish_post(post_1.id)
    assert res["status"] == "pending_moderation"
    await db_session.refresh(post_1)
    assert post_1.status == PostStatus.GENERATED

    # Одобрение админом публикует пост
    approve_msg = await handle_moderation_callback(f"approve_post:{post_1.id}")
    assert "одобрен и опубликован" in approve_msg
    await db_session.refresh(post_1)
    assert post_1.status == PostStatus.PUBLISHED

    # Отклонение админом отменяет публикацию
    reject_msg = await handle_moderation_callback(f"reject_post:{post_2.id}")
    assert "отклонён модератором" in reject_msg
    await db_session.refresh(post_2)
    assert post_2.status == PostStatus.FAILED


async def test_bot_commands_presets_flow(
    db_session: AsyncSession,
    monkeypatch,
):
    """Проверяет создание, просмотр и удаление тематических рубрик через команды бота."""
    _patch_sessions(monkeypatch, db_session)

    create_reply = await handle_command("/add_preset AI Weekly | #aiweekly | @ai_weekly_ch")
    assert "Рубрика #" in create_reply
    assert "AI Weekly" in create_reply

    list_reply = await handle_command("/list_presets")
    assert "AI Weekly" in list_reply
    assert "#aiweekly" in list_reply
    assert "@ai_weekly_ch" in list_reply

    # Извлекаем ID созданной рубрики и удаляем её
    created_id = create_reply.split("#", maxsplit=1)[1].split()[0]
    del_reply = await handle_command(f"/del_preset {created_id}")
    assert f"Рубрика #{created_id} удалена" in del_reply
