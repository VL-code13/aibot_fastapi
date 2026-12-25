"""Слой REST API (FastAPI): маршрутизация, авторизация по API-ключу и управление транзакциями."""

import asyncio
import secrets

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.generator import generate_post_for_news, get_news_for_generation
from app.ai.openai_client import OpenAIGeneratorClient
from app.api.schemas import (
    CollectRequest,
    CollectResponse,
    CollectTarget,
    GenerateRequest,
    KeywordCreate,
    KeywordOut,
    KeywordUpdate,
    NewsItemOut,
    PostOut,
    SourceCreate,
    SourceOut,
    SourceUpdate,
)
from app.config import settings
from app.database import get_db
from app.models import Keyword, NewsItem, Post, PostStatus, Source
from app.tasks import collect_sites_task, collect_telegram_task

# Единый роутер с префиксом /api группирует все маршруты
# в интерактивной документации Swagger (/docs).
router = APIRouter(prefix="/api")

# Схема безопасности OpenAPI: добавляет поддержку заголовка X-API-Key и кнопку Authorize в /docs.
# auto_error=False позволяет нам самим решить, требовать ли ключ (если API_SECRET_KEY пуст — нет).
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def verify_api_key(api_key: str | None = Security(_api_key_header)) -> None:
    """Проверяет заголовок X-API-Key для защищённых (изменяющих состояние) эндпоинтов.

    Если в конфигурации settings.API_SECRET_KEY не задан (пустая строка), проверка пропускается,
    чтобы не усложнять локальный запуск и существующие тесты.
    """
    expected_key = settings.API_SECRET_KEY.strip()
    if not expected_key:
        return

    # secrets.compare_digest сравнивает строки за фиксированное время (защита от timing-атак).
    if not api_key or not secrets.compare_digest(api_key, expected_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Недействительный или отсутствующий заголовок X-API-Key",
        )


def get_ai_client() -> OpenAIGeneratorClient:
    """Фабрика зависимости (Dependency Injection) для подмены AI-клиента в тестах."""
    return OpenAIGeneratorClient()


# --- Управление источниками (/api/sources/) ---
@router.get(
    "/sources/",
    response_model=list[SourceOut],
    summary="Получить список всех источников",
    tags=["Sources"],
)
async def list_sources(db: AsyncSession = Depends(get_db)) -> list[Source]:
    """Возвращает полный список настроенных сайтов и Telegram-каналов."""
    result = await db.execute(select(Source).order_by(Source.id))
    return list(result.scalars().all())


@router.post(
    "/sources/",
    response_model=SourceOut,
    status_code=status.HTTP_201_CREATED,
    summary="Добавить новый источник новостей",
    tags=["Sources"],
    dependencies=[Depends(verify_api_key)],
)
async def create_source(payload: SourceCreate, db: AsyncSession = Depends(get_db)) -> Source:
    """Создаёт источник новостей; дубликаты URL перехватываются глобальным handler в main.py."""
    source = Source(**payload.model_dump())
    db.add(source)
    await db.commit()
    await db.refresh(source)
    return source


@router.patch(
    "/sources/{source_id}",
    response_model=SourceOut,
    summary="Обновить параметры источника",
    tags=["Sources"],
    dependencies=[Depends(verify_api_key)],
)
async def update_source(
    source_id: int,
    payload: SourceUpdate,
    db: AsyncSession = Depends(get_db),
) -> Source:
    """Частичное обновление (PATCH) только явно переданных полей модели."""
    source = await db.get(Source, source_id)
    if not source:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Источник не найден")

    # exclude_unset=True защищает непереданные поля от перезаписи значениями None.
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(source, field, value)

    await db.commit()
    await db.refresh(source)
    return source


@router.delete(
    "/sources/{source_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Удалить источник новостей",
    tags=["Sources"],
    dependencies=[Depends(verify_api_key)],
)
async def delete_source(source_id: int, db: AsyncSession = Depends(get_db)) -> None:
    """Удаляет источник новостей по первичному ключу."""
    source = await db.get(Source, source_id)
    if not source:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Источник не найден")

    await db.delete(source)
    await db.commit()


# --- Управление ключевыми словами (/api/keywords/) ---
@router.get(
    "/keywords/",
    response_model=list[KeywordOut],
    summary="Получить список ключевых слов",
    tags=["Keywords"],
)
async def list_keywords(db: AsyncSession = Depends(get_db)) -> list[Keyword]:
    """Возвращает словарь ключевых слов для фильтрации новостей."""
    result = await db.execute(select(Keyword).order_by(Keyword.id))
    return list(result.scalars().all())


@router.post(
    "/keywords/",
    response_model=KeywordOut,
    status_code=status.HTTP_201_CREATED,
    summary="Добавить ключевое слово",
    tags=["Keywords"],
    dependencies=[Depends(verify_api_key)],
)
async def create_keyword(payload: KeywordCreate, db: AsyncSession = Depends(get_db)) -> Keyword:
    """Нормализует слово в нижний регистр (исключение дублей по регистру) и сохраняет в БД."""
    normalized_word = payload.word.strip().lower()
    if not normalized_word:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ключевое слово не может состоять только из пробелов",
        )

    kw = Keyword(word=normalized_word)
    db.add(kw)
    await db.commit()
    await db.refresh(kw)
    return kw


@router.delete(
    "/keywords/{keyword_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Удалить ключевое слово",
    tags=["Keywords"],
    dependencies=[Depends(verify_api_key)],
)
async def delete_keyword(keyword_id: int, db: AsyncSession = Depends(get_db)) -> None:
    """Удаляет ключевое слово из фильтра по первичному ключу."""
    kw = await db.get(Keyword, keyword_id)
    if not kw:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ключевое слово не найдено"
        )

    await db.delete(kw)
    await db.commit()


# --- Просмотр новостей, истории постов и ручное управление конвейером ---
@router.get(
    "/news/",
    response_model=list[NewsItemOut],
    summary="Получить собранные новости",
    tags=["News & Posts"],
)
async def list_news(
    # Пагинация (limit + offset):
    # limit — сколько записей вернуть за один запрос (не больше 200, чтобы не перегружать сеть),
    # offset — сколько первых записей пропустить (для перехода на 2-ю, 3-ю страницу и т. д.).
    limit: int = Query(default=50, ge=1, le=200, description="Максимальное количество записей"),
    offset: int = Query(default=0, ge=0, description="Сколько первых записей пропустить"),
    db: AsyncSession = Depends(get_db),
) -> list[NewsItem]:
    """Возвращает последние собранные новости с поддержкой постраничной навигации."""
    result = await db.execute(
        select(NewsItem).order_by(NewsItem.published_at.desc()).offset(offset).limit(limit)
    )
    return list(result.scalars().all())


@router.get(
    "/posts/",
    response_model=list[PostOut],
    summary="Получить историю сгенерированных постов",
    tags=["News & Posts"],
)
async def list_posts(
    status_filter: PostStatus | None = Query(
        default=None, alias="status", description="Фильтр по статусу поста"
    ),
    limit: int = Query(default=50, ge=1, le=200, description="Максимальное количество записей"),
    offset: int = Query(default=0, ge=0, description="Сколько первых записей пропустить"),
    db: AsyncSession = Depends(get_db),
) -> list[Post]:
    """Возвращает журнал постов с фильтрацией по статусу и постраничной навигацией."""
    query = select(Post).order_by(Post.id.desc()).offset(offset).limit(limit)
    if status_filter is not None:
        query = query.where(Post.status == status_filter)
    result = await db.execute(query)
    return list(result.scalars().all())


@router.get(
    "/posts/errors",
    response_model=list[PostOut],
    summary="Получить логи ошибок генерации и публикации",
    tags=["News & Posts"],
)
async def list_failed_posts(
    limit: int = Query(default=50, ge=1, le=200, description="Максимальное количество записей"),
    offset: int = Query(default=0, ge=0, description="Сколько первых записей пропустить"),
    db: AsyncSession = Depends(get_db),
) -> list[Post]:
    """Выборка сбойных постов (status == FAILED) для мониторинга отказов AI и Telegram."""
    result = await db.execute(
        select(Post)
        .where(Post.status == PostStatus.FAILED)
        .order_by(Post.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return list(result.scalars().all())


@router.post(
    "/collect/",
    response_model=CollectResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Запустить фоновый сбор новостей вручную",
    tags=["Collection"],
    dependencies=[Depends(verify_api_key)],
)
async def trigger_news_collection(
    # default_factory позволяет отправлять пустое тело {} (запустит сбор сайтов по умолчанию).
    payload: CollectRequest = Body(default_factory=CollectRequest),
) -> CollectResponse:
    """Ставит задачи парсинга в очереди RabbitMQ без блокировки HTTP-запроса (HTTP 202)."""
    task_ids: dict[str, str] = {}

    # Вызов .delay() выполняет синхронную публикацию сообщения в сокет RabbitMQ,
    # поэтому выносим его в поток через asyncio.to_thread, чтобы не блокировать event loop.
    if payload.target in (CollectTarget.SITE, CollectTarget.ALL):
        site_task = await asyncio.to_thread(collect_sites_task.delay)
        task_ids["default"] = str(site_task.id)

    if payload.target in (CollectTarget.TG, CollectTarget.ALL):
        tg_task = await asyncio.to_thread(collect_telegram_task.delay)
        task_ids["collect_telegram"] = str(tg_task.id)

    return CollectResponse(
        status="queued",
        target=payload.target,
        task_ids=task_ids,
    )


@router.post(
    "/generate/",
    response_model=PostOut,
    status_code=status.HTTP_201_CREATED,
    summary="Сгенерировать пост для новости вручную через AI",
    tags=["Generation"],
    dependencies=[Depends(verify_api_key)],
)
async def generate_post_manually(
    # default_factory позволяет вызывать эндпоинт с пустым телом {} без ошибки 422.
    payload: GenerateRequest = Body(default_factory=GenerateRequest),
    db: AsyncSession = Depends(get_db),
    ai_client: OpenAIGeneratorClient = Depends(get_ai_client),
) -> Post:
    """Синхронный запуск сервисного слоя генерации по news_id или для последней необработанной."""
    news = await get_news_for_generation(db=db, news_id=payload.news_id)
    if not news:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Подходящая новость для генерации не найдена",
        )

    post = await generate_post_for_news(db=db, news=news, ai_client=ai_client)
    # Запись со статусом FAILED уже зафиксирована в БД, клиенту транслируем 502 Bad Gateway.
    if post.status == PostStatus.FAILED:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=post.error_message or "Ошибка генерации поста через AI",
        )
    return post


@router.patch(
    "/keywords/{keyword_id}",
    response_model=KeywordOut,
    summary="Обновить ключевое слово",
    tags=["Keywords"],
    dependencies=[Depends(verify_api_key)],
)
async def update_keyword(
    keyword_id: int,
    payload: KeywordUpdate,
    db: AsyncSession = Depends(get_db),
) -> Keyword:
    """Нормализует новое слово в нижний регистр и обновляет запись по ID."""
    kw = await db.get(Keyword, keyword_id)
    if not kw:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Ключевое слово не найдено",
        )

    normalized_word = payload.word.strip().lower()
    if not normalized_word:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ключевое слово не может состоять только из пробелов",
        )

    kw.word = normalized_word
    await db.commit()
    await db.refresh(kw)
    return kw
