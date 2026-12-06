"""Тесты клиента OpenAI, генератора постов и ручного эндпоинта POST /api/generate/."""

from datetime import UTC, datetime

import httpx
import pytest
from openai import RateLimitError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.generator import generate_post_for_news
from app.ai.openai_client import AIGenerationError, OpenAIGeneratorClient
from app.api.endpoints import get_ai_client
from app.main import app
from app.models import NewsItem, PostStatus


class FakeCompletions:
    """Имитация client.chat.completions для проверки обработки ответов и ошибок OpenAI."""

    def __init__(self, reply_text: str | None = None, exc: Exception | None = None) -> None:
        self._reply_text = reply_text
        self._exc = exc

    async def create(self, **kwargs):
        """Возвращает фиктивный объект ответа ChatCompletion или выбрасывает исключение."""
        if self._exc:
            raise self._exc

        class _Msg:
            content = self._reply_text

        class _Choice:
            message = _Msg()

        class _Resp:
            choices = [_Choice()]

        return _Resp()


class FakeAsyncOpenAI:
    """Имитация клиента AsyncOpenAI."""

    def __init__(self, reply_text: str | None = None, exc: Exception | None = None) -> None:
        class _Chat:
            completions = FakeCompletions(reply_text=reply_text, exc=exc)

        self.chat = _Chat()


async def test_openai_client_rate_limit_handling():
    """Проверка преобразования RateLimitError в AIGenerationError."""
    req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    resp = httpx.Response(status_code=429, request=req)
    rate_err = RateLimitError("Rate limit reached", response=resp, body=None)

    ai_client = OpenAIGeneratorClient(client=FakeAsyncOpenAI(exc=rate_err))
    with pytest.raises(AIGenerationError, match="rate limit"):
        await ai_client.generate_telegram_post("Тестовая новость")


async def test_generate_post_success_and_failure(db_session: AsyncSession):
    """Проверка сохранения постов со статусами GENERATED и FAILED в БД."""
    news = NewsItem(
        content_hash="d" * 64,
        title="Вышел Pytest 9.2",
        url="https://example.com/pytest",
        summary="Новые фичи для асинхронного тестирования",
        source="Habr",
        published_at=datetime.now(UTC),
    )
    db_session.add(news)
    await db_session.commit()

    # 1. Успешная генерация
    ok_client = OpenAIGeneratorClient(
        client=FakeAsyncOpenAI(reply_text="🚀 Вышел Pytest 9.2! Подписывайтесь на канал!")
    )
    ok_post = await generate_post_for_news(db=db_session, news=news, ai_client=ok_client)
    assert ok_post.status == PostStatus.GENERATED
    assert "Pytest 9.2" in ok_post.generated_text

    # 2. Сбой API -> пост сохраняется со статусом FAILED
    err_client = OpenAIGeneratorClient(client=FakeAsyncOpenAI(reply_text=""))
    failed_post = await generate_post_for_news(db=db_session, news=news, ai_client=err_client)
    assert failed_post.status == PostStatus.FAILED
    assert failed_post.error_message is not None


async def test_manual_generate_endpoint(client: httpx.AsyncClient, db_session: AsyncSession):
    """Проверка ручной генерации через POST /api/generate/."""
    news = NewsItem(
        content_hash="e" * 64,
        title="Анонс FastAPI",
        url="https://example.com/fastapi",
        summary="Краткое описание",
        source="Habr",
        published_at=datetime.now(UTC),
    )
    db_session.add(news)
    await db_session.commit()

    fake_ai = OpenAIGeneratorClient(
        client=FakeAsyncOpenAI(reply_text="🔥 Свежий анонс FastAPI! Читайте подробности!")
    )
    app.dependency_overrides[get_ai_client] = lambda: fake_ai
    try:
        resp = await client.post("/api/generate/", json={"news_id": news.id})
        assert resp.status_code == 201
        data = resp.json()
        assert data["news_id"] == news.id
        assert data["status"] == "generated"
        assert "Свежий анонс FastAPI" in data["generated_text"]
    finally:
        app.dependency_overrides.pop(get_ai_client, None)
