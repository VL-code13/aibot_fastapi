"""Слой REST API (FastAPI): маршрутизация, авторизация по API-ключу и управление транзакциями."""

import asyncio
import secrets

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.discovery_session import (
    DiscoverySessionState,
    load_discovery_session,
    save_discovery_session,
)
from app.ai.generator import generate_post_for_news, get_news_for_generation
from app.ai.openai_client import AIGenerationError, OpenAIGeneratorClient
from app.ai.source_discoverer import AISourceDiscoverer, normalize_source_identifier
from app.api.schemas import (
    CollectRequest,
    CollectResponse,
    CollectTarget,
    GenerateRequest,
    KeywordCreate,
    KeywordOut,
    NewsItemOut,
    PostOut,
    SourceCandidateOut,
    SourceCreate,
    SourceDiscoverCommitRequest,
    SourceDiscoverCommitResponse,
    SourceDiscoverRequest,
    SourceDiscoverResponse,
    SourceOut,
    SourceUpdate,
    TopicProfileCreate,
    TopicProfileOut,
    TopicProfileUpdate,
)
from app.config import settings
from app.database import get_db
from app.models import Keyword, NewsItem, Post, PostStatus, Source, SourceType, TopicProfile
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


def get_source_discoverer() -> AISourceDiscoverer:
    """Фабрика зависимости для подбора источников через AI (удобно подменять в тестах)."""
    return AISourceDiscoverer()


async def _resolve_keywords_by_ids(db: AsyncSession, keyword_ids: list[int]) -> list[Keyword]:
    """Загружает объекты Keyword по списку ID и проверяет, что все переданные ID существуют."""
    if not keyword_ids:
        return []
    unique_ids = list(dict.fromkeys(keyword_ids))
    result = await db.execute(select(Keyword).where(Keyword.id.in_(unique_ids)))
    found = list(result.scalars().all())
    if len(found) != len(unique_ids):
        found_ids = {kw.id for kw in found}
        missing = [kw_id for kw_id in unique_ids if kw_id not in found_ids]
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Ключевые слова с ID {missing} не найдены",
        )
    return found


async def _ensure_profile_exists(db: AsyncSession, profile_id: int | None) -> None:
    """Проверяет существование тематического пресета перед привязкой источника."""
    if profile_id is None:
        return
    profile = await db.get(TopicProfile, profile_id)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Тематический профиль id={profile_id} не найден",
        )


async def _ensure_unique_source_in_profile(
    db: AsyncSession,
    *,
    profile_id: int | None,
    url: str,
    exclude_source_id: int | None = None,
) -> None:
    """Проверяет отсутствие дубликата URL внутри одного профиля (включая profile_id=None).

    В стандарте SQL выражение (NULL, url) не конфликтует по UNIQUE CONSTRAINT,
    поэтому явная проверка защищает общий список источников от дублирования.
    """
    stmt = select(Source.id).where(Source.url == url)
    if profile_id is None:
        stmt = stmt.where(Source.profile_id.is_(None))
    else:
        stmt = stmt.where(Source.profile_id == profile_id)
    if exclude_source_id is not None:
        stmt = stmt.where(Source.id != exclude_source_id)

    exists = await db.execute(stmt)
    if exists.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Источник с таким URL уже добавлен в выбранный профиль",
        )


# --- Управление тематическими пресетами (/api/presets/) ---
@router.get(
    "/presets/",
    response_model=list[TopicProfileOut],
    summary="Получить список тематических пресетов",
    tags=["Topic Presets"],
)
async def list_presets(db: AsyncSession = Depends(get_db)) -> list[TopicProfile]:
    """Возвращает все настроенные тематические профили вместе со списками ключевых слов."""
    result = await db.execute(select(TopicProfile).order_by(TopicProfile.id))
    return list(result.scalars().all())


@router.post(
    "/presets/",
    response_model=TopicProfileOut,
    status_code=status.HTTP_201_CREATED,
    summary="Создать тематический пресет",
    tags=["Topic Presets"],
    dependencies=[Depends(verify_api_key)],
)
async def create_preset(
    payload: TopicProfileCreate,
    db: AsyncSession = Depends(get_db),
) -> TopicProfile:
    """Создаёт именованный профиль тематики со связкой ключевых слов и стоп-слов."""
    keywords = await _resolve_keywords_by_ids(db, payload.keyword_ids)
    profile = TopicProfile(
        name=payload.name.strip(),
        exclude_keywords=payload.exclude_keywords,
        hashtag=payload.hashtag.strip() if payload.hashtag else None,
        custom_prompt=payload.custom_prompt,
        target_channel=payload.target_channel.strip() if payload.target_channel else None,
        enabled=payload.enabled,
        keywords=keywords,
    )
    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    return profile


@router.patch(
    "/presets/{profile_id}",
    response_model=TopicProfileOut,
    summary="Обновить параметры тематического пресета",
    tags=["Topic Presets"],
    dependencies=[Depends(verify_api_key)],
)
async def update_preset(
    profile_id: int,
    payload: TopicProfileUpdate,
    db: AsyncSession = Depends(get_db),
) -> TopicProfile:
    """Частично обновляет настройки пресета и при передаче keyword_ids заменяет набор слов."""
    profile = await db.get(TopicProfile, profile_id)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Тематический профиль не найден",
        )

    update_data = payload.model_dump(exclude_unset=True)
    if "keyword_ids" in update_data:
        keyword_ids = update_data.pop("keyword_ids") or []
        profile.keywords = await _resolve_keywords_by_ids(db, keyword_ids)

    for field, value in update_data.items():
        if isinstance(value, str) and field in ("name", "hashtag", "target_channel"):
            value = value.strip() or None
        setattr(profile, field, value)

    await db.commit()
    await db.refresh(profile)
    return profile


@router.delete(
    "/presets/{profile_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Удалить тематический пресет",
    tags=["Topic Presets"],
    dependencies=[Depends(verify_api_key)],
)
async def delete_preset(profile_id: int, db: AsyncSession = Depends(get_db)) -> None:
    """Удаляет тематический профиль; привязанные источники сохраняются с profile_id=None."""
    profile = await db.get(TopicProfile, profile_id)
    if not profile:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Тематический профиль не найден",
        )

    await db.delete(profile)
    await db.commit()


# --- Управление источниками (/api/sources/) ---
@router.get(
    "/sources/",
    response_model=list[SourceOut],
    summary="Получить список источников новостей",
    tags=["Sources"],
)
async def list_sources(
    profile_id: int | None = Query(
        default=None, description="Фильтр источников по ID тематического профиля"
    ),
    db: AsyncSession = Depends(get_db),
) -> list[Source]:
    """Возвращает список настроенных сайтов и Telegram-каналов (всех или для заданного профиля)."""
    stmt = select(Source).order_by(Source.id)
    if profile_id is not None:
        stmt = stmt.where(Source.profile_id == profile_id)
    result = await db.execute(stmt)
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
    """Создаёт источник новостей с проверкой уникальности пары (profile_id, url)."""
    await _ensure_profile_exists(db, payload.profile_id)
    await _ensure_unique_source_in_profile(db, profile_id=payload.profile_id, url=payload.url)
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

    update_data = payload.model_dump(exclude_unset=True)
    new_profile_id = update_data.get("profile_id", source.profile_id)
    new_url = update_data.get("url", source.url)

    if "profile_id" in update_data:
        await _ensure_profile_exists(db, new_profile_id)
    if "profile_id" in update_data or "url" in update_data:
        await _ensure_unique_source_in_profile(
            db,
            profile_id=new_profile_id,
            url=new_url,
            exclude_source_id=source.id,
        )

    # exclude_unset=True защищает непереданные поля от перезаписи значениями None.
    for field, value in update_data.items():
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
    profile_id: int | None = Query(
        default=None, description="Фильтр новостей по ID тематического профиля"
    ),
    limit: int = Query(default=50, ge=1, le=200, description="Максимальное количество записей"),
    offset: int = Query(default=0, ge=0, description="Сколько первых записей пропустить"),
    db: AsyncSession = Depends(get_db),
) -> list[NewsItem]:
    """Возвращает последние собранные новости с поддержкой постраничной навигации."""
    stmt = select(NewsItem).order_by(NewsItem.published_at.desc()).offset(offset).limit(limit)
    if profile_id is not None:
        stmt = stmt.where(NewsItem.profile_id == profile_id)
    result = await db.execute(stmt)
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


@router.post(
    "/sources/discover",
    response_model=SourceDiscoverResponse,
    summary="Подобрать N уникальных источников через AI по текстовому описанию",
    tags=["Sources"],
    dependencies=[Depends(verify_api_key)],
)
async def discover_sources_endpoint(
    payload: SourceDiscoverRequest,
    db: AsyncSession = Depends(get_db),
    discoverer: AISourceDiscoverer = Depends(get_source_discoverer),
) -> SourceDiscoverResponse:
    """Подбирает до N уникальных и проверенных источников или добирает ещё N по session_id."""
    if payload.more and payload.session_id:
        session = await load_discovery_session(payload.session_id)
        if not session:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Сессия поиска источников не найдена или устарела",
            )
    else:
        if not payload.query or not payload.query.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Укажите текстовое описание требований к источникам в поле query",
            )
        await _ensure_profile_exists(db, payload.profile_id)
        session = DiscoverySessionState(
            query=payload.query.strip(),
            source_type=payload.type,
            limit=payload.limit,
            profile_id=payload.profile_id,
        )

    try:
        candidates = await discoverer.discover_unique_sources(
            db,
            query=session.query,
            source_type=session.source_type,
            limit=session.limit,
            profile_id=session.profile_id,
            extra_excluded_urls=session.seen_urls,
        )
    except AIGenerationError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    session.candidates = candidates
    session.selected_indices = []
    for cand in candidates:
        norm = normalize_source_identifier(cand.url, session.source_type).lower()
        if norm not in session.seen_urls:
            session.seen_urls.append(norm)

    await save_discovery_session(session)

    return SourceDiscoverResponse(
        session_id=session.session_id,
        query=session.query,
        type=session.source_type,
        limit=session.limit,
        profile_id=session.profile_id,
        candidates=[
            SourceCandidateOut(
                index=idx,
                name=cand.name,
                type=cand.type,
                url=cand.url,
                reason=cand.reason,
                meta=cand.meta,
            )
            for idx, cand in enumerate(candidates)
        ],
    )


@router.post(
    "/sources/discover/{session_id}/commit",
    response_model=SourceDiscoverCommitResponse,
    summary="Сохранить выбранные источники из AI-сессии и опционально запустить сбор",
    tags=["Sources"],
    dependencies=[Depends(verify_api_key)],
)
async def commit_discovered_sources(
    session_id: str,
    payload: SourceDiscoverCommitRequest,
    db: AsyncSession = Depends(get_db),
) -> SourceDiscoverCommitResponse:
    """Добавляет отмеченные кандидаты в таблицу sources и при collect_now=True запускает парсинг."""
    session = await load_discovery_session(session_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Сессия поиска источников не найдена или устарела",
        )

    added: list[Source] = []
    unique_indices = list(dict.fromkeys(payload.selected_indices))

    for idx in unique_indices:
        if idx < 0 or idx >= len(session.candidates):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Некорректный индекс кандидата: {idx}",
            )
        cand = session.candidates[idx]
        stmt = select(Source.id).where(Source.url == cand.url)
        if session.profile_id is None:
            stmt = stmt.where(Source.profile_id.is_(None))
        else:
            stmt = stmt.where(Source.profile_id == session.profile_id)
        if (await db.execute(stmt)).scalar_one_or_none() is not None:
            continue

        src = Source(
            profile_id=session.profile_id,
            type=cand.type,
            name=cand.name,
            url=cand.url,
            enabled=True,
        )
        db.add(src)
        added.append(src)

    if added:
        await db.commit()
        for src in added:
            await db.refresh(src)

    task_id: str | None = None
    if payload.collect_now:
        if session.source_type == SourceType.SITE:
            task = await asyncio.to_thread(collect_sites_task.delay)
        else:
            task = await asyncio.to_thread(collect_telegram_task.delay)
        task_id = str(task.id)

    return SourceDiscoverCommitResponse(
        session_id=session.session_id,
        added_sources=[SourceOut.model_validate(s) for s in added],
        collection_queued=payload.collect_now,
        task_id=task_id,
    )
