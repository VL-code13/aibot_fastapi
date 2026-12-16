"""Общая логика фильтрации, дедупликации и подготовки новостей к сохранению."""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import NewsItem
from app.utils import (
    compute_content_hash,
    is_semantic_duplicate,
    matches_keywords,
    matches_language,
)

logger = logging.getLogger(__name__)


def _has_excluded_keyword(text: str, exclude_keywords: list[str] | None) -> bool:
    """Проверяет наличие стоп-слов в тексте новости (регистронезависимо).

    Если в пресете заданы стоп-слова (например, ['вакансия', 'вебинар']),
    совпадение хотя бы с одним из них отсеивает рекламный или нерелевантный шум.
    """
    if not exclude_keywords:
        return False
    lowered_text = text.lower()
    return any(stop.strip().lower() in lowered_text for stop in exclude_keywords if stop.strip())


async def _load_recent_news_texts(db: AsyncSession, hours: int) -> list[str]:
    """Загружает тексты новостей за последние `hours` часов из БД и текущей сессии.

    Зачем объединяем БД и `db.new`:
    Парсеры сохраняют пачку новостей одной транзакцией (`commit` в конце цикла).
    Если два разных сайта в одном запуске опубликовали пересказ одной и той же новости,
    первая статья ещё лежит в оперативной памяти сессии (`db.new`). Проверка обоих
    источников гарантирует, что вторая статья будет отсечена сразу же.
    """
    since = datetime.now(UTC) - timedelta(hours=hours)

    # 1. Достаём заголовок и краткое описание уже сохранённых в PostgreSQL новостей.
    result = await db.execute(
        select(NewsItem.title, NewsItem.summary, NewsItem.raw_text).where(
            NewsItem.published_at >= since
        )
    )
    texts = [
        raw_text if raw_text else f"{title} {summary}" for title, summary, raw_text in result.all()
    ]

    # 2. Добавляем ещё не закоммиченные объекты NewsItem из текущей сессии SQLAlchemy.
    for obj in db.new:
        if isinstance(obj, NewsItem):
            texts.append(obj.raw_text if obj.raw_text else f"{obj.title} {obj.summary}")

    return texts


async def create_news_if_new(
    db: AsyncSession,
    *,
    source_name: str,
    title: str,
    summary: str,
    published_at: datetime,
    url: str | None = None,
    raw_text: str | None = None,
    keywords: list[str],
    exclude_keywords: list[str] | None = None,
    profile_id: int | None = None,
    hint_lang: str | None = None,
) -> NewsItem | None:
    """Проверяет свежесть, фильтры пресета, уникальность и добавляет новость в сессию БД."""
    # 1. Фильтр свежести: отсекаем старые статьи за пределами окна хранения DEDUP_TTL_DAYS.
    cutoff = datetime.now(UTC) - timedelta(days=settings.DEDUP_TTL_DAYS)
    normalized_pub = (
        published_at.replace(tzinfo=UTC) if published_at.tzinfo is None else published_at
    )
    if normalized_pub < cutoff:
        return None

    text_to_check = raw_text or f"{title} {summary}"

    # 2. Языковой фильтр: пропускаем только разрешённые языки (например, ['ru', 'en']).
    if not matches_language(text_to_check, settings.ALLOWED_LANGUAGES, hint_lang=hint_lang):
        return None

    # 3. Фильтр стоп-слов пресета (Negative Keywords): отсекаем шум до проверки ключевых слов.
    if _has_excluded_keyword(text_to_check, exclude_keywords):
        return None

    # 4. Тематический фильтр: проверяем вхождение ключевых слов пресета или общего словаря.
    if not matches_keywords(text_to_check, keywords):
        return None

    # 5. Точная дедупликация по SHA-256 отпечатку канонического URL (или источник+заголовок).
    # Быстрый индексный запрос — отсекает повторный парсинг одной и той же ссылки.
    content_hash = compute_content_hash(source=source_name, title=title, url=url)
    exists = await db.execute(select(NewsItem.id).where(NewsItem.content_hash == content_hash))
    if exists.scalar_one_or_none() is not None:
        return None

    # 6. Семантическая дедупликация (TF-IDF + косинусное сходство):
    # отсекает пересказы одной и той же новости разными СМИ за последние N часов
    # до записи в PostgreSQL и до траты платных токенов AI.
    if settings.SEMANTIC_DEDUP_HOURS > 0 and settings.SEMANTIC_SIMILARITY_THRESHOLD < 1.0:
        recent_texts = await _load_recent_news_texts(db, hours=settings.SEMANTIC_DEDUP_HOURS)
        if is_semantic_duplicate(
            candidate_text=text_to_check,
            existing_texts=recent_texts,
            threshold=settings.SEMANTIC_SIMILARITY_THRESHOLD,
        ):
            logger.info(
                "Пропущен семантический дубль новости '%s' из источника '%s'",
                title[:80],
                source_name,
            )
            return None

    # 7. Все проверки пройдены — регистрируем новость с привязкой к тематическому профилю.
    news_item = NewsItem(
        profile_id=profile_id,
        content_hash=content_hash,
        title=title,
        url=url,
        summary=summary,
        source=source_name,
        published_at=normalized_pub,
        raw_text=raw_text,
    )
    db.add(news_item)
    return news_item


def resolve_source_filter_rules(
    source: object,
    fallback_keywords: list[str],
) -> tuple[list[str], list[str], int | None] | None:
    """Определяет правила фильтрации для конкретного источника новостей.

    Возвращает кортеж (keywords, exclude_keywords, profile_id) или None,
    если привязанный тематический профиль существует, но поставлен на паузу (enabled=False).
    """
    profile = getattr(source, "profile", None)
    if profile is not None:
        if not profile.enabled:
            return None
        profile_words = [kw.word for kw in profile.keywords]
        return profile_words, list(profile.exclude_keywords or []), profile.id

    return fallback_keywords, [], None
