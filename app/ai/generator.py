"""Сервис генерации постов для Telegram на основе собранных новостей."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.openai_client import AIGenerationError, OpenAIGeneratorClient
from app.models import NewsItem, Post, PostStatus


def build_news_prompt_input(news: NewsItem) -> str:
    """Формирует структурированный входной текст новости для передачи в нейросеть."""
    # Если есть полный текст поста из Telegram (raw_text) — берём его,
    # иначе используем краткое описание из RSS-ленты (summary).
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

    # Ищем самую свежую новость, для которой ещё нет ни одной записи в таблице posts.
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
    """Генерирует пост для новости с защитой от параллельных дублей и сохраняет в posts."""
    # 1. Защита от гонки (Concurrency Guard):
    # Блокируем строку конкретной новости в базе данных на время текущей транзакции
    # (в PostgreSQL это выполняется через SQL-команду SELECT ... FOR UPDATE).
    # Если второй процесс (например, параллельный воркер или ручной запрос /api/generate/)
    # одновременно запустит генерацию для этой же новости, он подождёт окончания первого.
    await db.execute(select(NewsItem.id).where(NewsItem.id == news.id).with_for_update())

    # 2. Проверка идемпотентности (экономия токенов OpenAI):
    # Проверяем, не появился ли уже готовый (GENERATED) или опубликованный (PUBLISHED) пост
    # для этой новости. Если да — сразу возвращаем его без повторного обращения к нейросети.
    # (Посты со статусом FAILED не мешают повторить генерацию заново.)
    existing_res = await db.execute(
        select(Post)
        .where(
            Post.news_id == news.id,
            Post.status.in_([PostStatus.GENERATED, PostStatus.PUBLISHED]),
        )
        .order_by(Post.id.desc())
        .limit(1)
    )
    existing_post = existing_res.scalar_one_or_none()
    if existing_post is not None:
        return existing_post

    # 3. Если готового поста ещё нет — собираем текст новости и вызываем OpenAI API.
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
        # При сбое нейросети не падаем, а сохраняем причину в error_message со статусом FAILED.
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
