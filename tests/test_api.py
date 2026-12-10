"""Интеграционные тесты эндпоинтов REST API на базе httpx.AsyncClient."""

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import NewsItem, Post, PostStatus


async def test_sources_crud_flow(client: AsyncClient):
    """Проверка полного цикла CRUD для источников новостей и защиты от дублей."""
    # 1. Создание источника
    create_resp = await client.post(
        "/api/sources/",
        json={
            "type": "site",
            "name": "Habr Python",
            "url": "https://habr.com/ru/rss/hubs/python/articles/",
            "enabled": True,
        },
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    source_id = created["id"]
    assert created["name"] == "Habr Python"
    assert created["enabled"] is True

    # 2. Попытка создать дубликат с тем же URL -> 400 Bad Request
    dup_resp = await client.post(
        "/api/sources/",
        json={
            "type": "site",
            "name": "Habr Copy",
            "url": "https://habr.com/ru/rss/hubs/python/articles/",
        },
    )
    assert dup_resp.status_code == 400

    # 3. Получение списка источников
    list_resp = await client.get("/api/sources/")
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    # 4. Частичное обновление (отключение источника через PATCH)
    patch_resp = await client.patch(
        f"/api/sources/{source_id}",
        json={"enabled": False, "name": "Habr Python (Disabled)"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["enabled"] is False
    assert patch_resp.json()["name"] == "Habr Python (Disabled)"

    # 5. Удаление источника -> 204 No Content
    del_resp = await client.delete(f"/api/sources/{source_id}")
    assert del_resp.status_code == 204

    # 6. Повторное удаление несуществующего источника -> 404 Not Found
    not_found_resp = await client.delete(f"/api/sources/{source_id}")
    assert not_found_resp.status_code == 404


async def test_keywords_crud_and_normalization(client: AsyncClient):
    """Проверка добавления, нормализации регистра, дублей и удаления ключевых слов."""
    # Создаём слово с пробелами и заглавными буквами
    resp = await client.post("/api/keywords/", json={"word": "  FastAPI  "})
    assert resp.status_code == 201
    kw = resp.json()
    assert kw["word"] == "fastapi"

    # Дубликат в другом регистре должен отклоняться -> 400
    dup_resp = await client.post("/api/keywords/", json={"word": "FASTAPI"})
    assert dup_resp.status_code == 400

    # Список ключевых слов
    list_resp = await client.get("/api/keywords/")
    assert list_resp.status_code == 200
    assert [item["word"] for item in list_resp.json()] == ["fastapi"]

    # Удаление
    del_resp = await client.delete(f"/api/keywords/{kw['id']}")
    assert del_resp.status_code == 204


async def test_news_posts_and_error_logs(client: AsyncClient, db_session: AsyncSession):
    """Проверка просмотра новостей, фильтрации постов по статусу и логов ошибок."""
    news = NewsItem(
        content_hash="c" * 64,
        title="Релиз SQLAlchemy 2.1",
        url="https://example.com/sqla",
        summary="Краткая выжимка",
        source="Habr",
        published_at=datetime.now(UTC),
    )
    db_session.add(news)
    await db_session.commit()

    published_post = Post(
        news_id=news.id,
        generated_text="✅ Опубликованный пост",
        status=PostStatus.PUBLISHED,
        published_at=datetime.now(UTC),
    )
    failed_post = Post(
        news_id=news.id,
        generated_text="❌ Пост с ошибкой",
        status=PostStatus.FAILED,
        error_message="OpenAI RateLimitError: 429 Too Many Requests",
    )
    db_session.add_all([published_post, failed_post])
    await db_session.commit()

    # Проверяем список новостей
    news_resp = await client.get("/api/news/")
    assert news_resp.status_code == 200
    assert len(news_resp.json()) == 1
    assert news_resp.json()[0]["title"] == "Релиз SQLAlchemy 2.1"

    # Проверяем фильтр по статусу постов
    posts_resp = await client.get("/api/posts/", params={"status": "published"})
    assert posts_resp.status_code == 200
    posts_data = posts_resp.json()
    assert len(posts_data) == 1
    assert posts_data[0]["status"] == "published"

    # Проверяем эндпоинт логов ошибок (/api/posts/errors)
    errors_resp = await client.get("/api/posts/errors")
    assert errors_resp.status_code == 200
    errors_data = errors_resp.json()
    assert len(errors_data) == 1
    assert errors_data[0]["status"] == "failed"
    assert "429 Too Many Requests" in errors_data[0]["error_message"]


async def test_trigger_news_collection(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Проверяет постановку фоновых задач сбора новостей в очереди Celery по HTTP 202."""
    from types import SimpleNamespace

    from app.tasks import collect_sites_task, collect_telegram_task

    # Изоляция от брокера RabbitMQ: подменяем .delay() на возврат фиктивного AsyncResult с id.
    monkeypatch.setattr(
        collect_sites_task,
        "delay",
        lambda: SimpleNamespace(id="site-task-uuid-1"),
    )
    monkeypatch.setattr(
        collect_telegram_task,
        "delay",
        lambda: SimpleNamespace(id="tg-task-uuid-2"),
    )

    # 1. Вызов с пустым телом {} — по умолчанию запускается только сбор сайтов (target="site").
    resp_default = await client.post("/api/collect/", json={})
    assert resp_default.status_code == 202
    assert resp_default.json() == {
        "status": "queued",
        "target": "site",
        "task_ids": {"default": "site-task-uuid-1"},
    }

    # 2. Вызов с target="all" — запускаются обе очереди (default и collect_telegram).
    resp_all = await client.post("/api/collect/", json={"target": "all"})
    assert resp_all.status_code == 202
    assert resp_all.json() == {
        "status": "queued",
        "target": "all",
        "task_ids": {
            "default": "site-task-uuid-1",
            "collect_telegram": "tg-task-uuid-2",
        },
    }
