"""Интеграционные тесты REST API эндпоинтов (sources, keywords, news, posts, collect, security)."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import NewsItem, Post, PostStatus
from app.tasks import collect_sites_task, collect_telegram_task


async def test_sources_crud_flow(client: AsyncClient) -> None:
    """Полный цикл CRUD для /api/sources/ и проверка защиты от дубликатов URL."""
    create_resp = await client.post(
        "/api/sources/",
        json={
            "type": "site",
            "name": "Habr Python",
            "url": "https://habr.com/ru/rss/hubs/python/articles/",
        },
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    assert created["name"] == "Habr Python"
    assert created["enabled"] is True
    source_id = created["id"]

    # Повторное создание источника с тем же URL должно вернуть 400 Bad Request
    dup_resp = await client.post(
        "/api/sources/",
        json={
            "type": "site",
            "name": "Habr Duplicate",
            "url": "https://habr.com/ru/rss/hubs/python/articles/",
        },
    )
    assert dup_resp.status_code == 400

    # Проверка списка источников
    list_resp = await client.get("/api/sources/")
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    # Частичное обновление (отключение источника)
    patch_resp = await client.patch(f"/api/sources/{source_id}", json={"enabled": False})
    assert patch_resp.status_code == 200
    assert patch_resp.json()["enabled"] is False

    # Удаление источника
    del_resp = await client.delete(f"/api/sources/{source_id}")
    assert del_resp.status_code == 204


async def test_keywords_crud_and_normalization(client: AsyncClient) -> None:
    """Проверка нормализации ключевых слов в нижний регистр и блокировки дублей."""
    resp1 = await client.post("/api/keywords/", json={"word": "  FastAPI  "})
    assert resp1.status_code == 201
    assert resp1.json()["word"] == "fastapi"
    kw_id = resp1.json()["id"]

    # Дубликат в другом регистре должен отклоняться
    resp_dup = await client.post("/api/keywords/", json={"word": "FASTAPI"})
    assert resp_dup.status_code == 400

    list_resp = await client.get("/api/keywords/")
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    del_resp = await client.delete(f"/api/keywords/{kw_id}")
    assert del_resp.status_code == 204


async def test_news_posts_and_error_logs(client: AsyncClient, db_session: AsyncSession) -> None:
    """Проверка просмотра новостей, истории постов и фильтрации логов ошибок (/api/posts/errors)."""
    news = NewsItem(
        content_hash="f" * 64,
        title="Вышел FastAPI 0.165",
        url="https://example.com/fastapi",
        summary="Краткое описание релиза",
        source="TechBlog",
        published_at=datetime.now(UTC),
    )
    db_session.add(news)
    await db_session.flush()

    post_ok = Post(
        news_id=news.id,
        generated_text="Отличный релиз FastAPI!",
        status=PostStatus.PUBLISHED,
        published_at=datetime.now(UTC),
    )
    post_err = Post(
        news_id=news.id,
        generated_text="",
        status=PostStatus.FAILED,
        error_message="OpenAI rate limit exceeded",
    )
    db_session.add_all([post_ok, post_err])
    await db_session.commit()

    news_resp = await client.get("/api/news/")
    assert news_resp.status_code == 200
    assert len(news_resp.json()) == 1

    posts_resp = await client.get("/api/posts/")
    assert posts_resp.status_code == 200
    assert len(posts_resp.json()) == 2

    errors_resp = await client.get("/api/posts/errors")
    assert errors_resp.status_code == 200
    errors = errors_resp.json()
    assert len(errors) == 1
    assert errors[0]["status"] == "failed"
    assert "rate limit" in errors[0]["error_message"]


async def test_trigger_news_collection(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет постановку фоновых задач сбора новостей в очереди Celery по HTTP 202."""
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


@pytest.mark.parametrize(
    "malicious_url",
    [
        "http://127.0.0.1:8000/api/sources/",
        "http://localhost:15672/",
        "http://rabbitmq:15672/",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.1/admin",
        "file:///etc/passwd",
    ],
)
async def test_create_source_blocks_ssrf_urls(
    client: AsyncClient,
    malicious_url: str,
) -> None:
    """Проверяет, что SSRF-валидатор отклоняет локальные, приватные и внутренние Docker-адреса."""
    response = await client.post(
        "/api/sources/",
        json={"type": "site", "name": "Malicious", "url": malicious_url},
    )
    assert response.status_code == 422


async def test_api_key_authentication_for_mutating_endpoints(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет защиту POST/PATCH/DELETE по X-API-Key при заданном API_SECRET_KEY."""
    from app.config import settings

    # Включаем проверку ключа для текущего теста.
    monkeypatch.setattr(settings, "API_SECRET_KEY", "super-secret-test-key")

    # 1. GET-запросы на чтение остаются доступными без ключа.
    get_resp = await client.get("/api/sources/")
    assert get_resp.status_code == 200

    # 2. POST без заголовка X-API-Key отклоняется со статусом 401 Unauthorized.
    no_key_resp = await client.post("/api/keywords/", json={"word": "security"})
    assert no_key_resp.status_code == 401

    # 3. POST с неверным ключом также отклоняется со статусом 401.
    wrong_key_resp = await client.post(
        "/api/keywords/",
        json={"word": "security"},
        headers={"X-API-Key": "wrong-key"},
    )
    assert wrong_key_resp.status_code == 401

    # 4. POST с корректным ключом успешно создаёт запись (201 Created).
    ok_resp = await client.post(
        "/api/keywords/",
        json={"word": "security"},
        headers={"X-API-Key": "super-secret-test-key"},
    )
    assert ok_resp.status_code == 201
    assert ok_resp.json()["word"] == "security"


async def test_news_and_posts_pagination_offset(client, db_session) -> None:
    """Проверяет постраничную выборку (limit и offset) и отклонение отрицательного offset."""
    from datetime import UTC, datetime, timedelta

    from app.models import NewsItem

    base_time = datetime.now(UTC)
    for idx in range(3):
        db_session.add(
            NewsItem(
                content_hash=f"{idx}" * 64,
                title=f"Новость #{idx}",
                url=f"https://example.com/news/{idx}",
                summary="Текст новости",
                source="Habr",
                published_at=base_time + timedelta(minutes=idx),
            )
        )
    await db_session.commit()

    # Первая страница: 1 самая свежая новость (Новость #2)
    resp_page1 = await client.get("/api/news/?limit=1&offset=0")
    assert resp_page1.status_code == 200
    assert [item["title"] for item in resp_page1.json()] == ["Новость #2"]

    # Вторая страница: пропускаем 1 запись (offset=1) и получаем Новость #1
    resp_page2 = await client.get("/api/news/?limit=1&offset=1")
    assert resp_page2.status_code == 200
    assert [item["title"] for item in resp_page2.json()] == ["Новость #1"]

    # Некорректный отрицательный offset должен отклоняться валидацией FastAPI (422)
    resp_invalid = await client.get("/api/news/?offset=-1")
    assert resp_invalid.status_code == 422


async def test_update_keyword_patch(client: AsyncClient) -> None:
    """Проверяет PATCH /api/keywords/{id}: нормализацию, 404, пустую строку и дубликат."""
    kw1 = (await client.post("/api/keywords/", json={"word": "python"})).json()
    await client.post("/api/keywords/", json={"word": "fastapi"})

    # 1. Успешное обновление с нормализацией пробелов и регистра.
    ok_resp = await client.patch(f"/api/keywords/{kw1['id']}", json={"word": "  PyTest  "})
    assert ok_resp.status_code == 200
    assert ok_resp.json()["word"] == "pytest"

    # 2. Несуществующий ID -> 404.
    not_found = await client.patch("/api/keywords/999999", json={"word": "django"})
    assert not_found.status_code == 404

    # 3. Пустая строка (из пробелов) -> 400.
    empty_resp = await client.patch(f"/api/keywords/{kw1['id']}", json={"word": "   "})
    assert empty_resp.status_code == 400

    # 4. Дубликат уже существующего слова -> 400.
    dup_resp = await client.patch(f"/api/keywords/{kw1['id']}", json={"word": "FASTAPI"})
    assert dup_resp.status_code == 400
