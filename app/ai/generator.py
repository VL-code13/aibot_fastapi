"""Сервис генерации постов для Telegram на основе собранных новостей."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.openai_client import AIGenerationError, OpenAIGeneratorClient
from app.models import NewsItem, Post, PostStatus


def build_news_prompt_input(news: NewsItem) -> str:
    """Формирует структурированный входной текст новости для передачи в нейросеть."""
    body = news.raw_text.strip() if news.raw_text else news.summary.strip()
    parts = [
        f"Заголовок: {news.title.strip()}",
        f"Источник: {news.source.strip()}",
        f"Текст новости:\n{body}",
    ]
    if news.url:
        parts.append(f"Ссылка на источник: {news.url.strip()}")
    return "\n\n".join(parts)


async def get_news_for_generation(db: AsyncSession, news_id: str | None = None) -> NewsItem | None:
    """Возвращает новость по ID или самую свежую необработанную новость."""
    if news_id is not None:
        return await db.get(NewsItem, news_id)

    processed_subquery = select(Post.news_id)
    result = await db.execute(
        select(NewsItem)
        .where(NewsItem.id.not_in(processed_subquery))
        .order_by(NewsItem.published_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def generate_post_for_news(
    db: AsyncSession,
    news: NewsItem,
    ai_client: OpenAIGeneratorClient | None = None,
) -> Post:
    """Генерирует пост для указанной новости и сохраняет результат в таблицу posts."""
    client = ai_client or OpenAIGeneratorClient()
    prompt_input = build_news_prompt_input(news)

    try:
        generated_text = await client.generate_telegram_post(prompt_input)
        post = Post(
            news_id=news.id,
            generated_text=generated_text,
            status=PostStatus.GENERATED,
        )
    except AIGenerationError as exc:
        post = Post(
            news_id=news.id,
            generated_text="",
            status=PostStatus.FAILED,
            error_message=str(exc),
        )

    db.add(post)
    await db.commit()
    await db.refresh(post)
    return post
