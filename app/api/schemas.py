"""Pydantic-схемы для валидации запросов и сериализации ответов REST API."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from app.models import PostStatus, SourceType


class SourceCreate(BaseModel):
    """Схема создания нового источника новостей."""

    type: SourceType = Field(
        ..., description="Тип источника: site (сайт/RSS) или tg (Telegram-канал)"
    )
    name: str = Field(
        ..., min_length=1, max_length=255, description="Человекочитаемое название источника"
    )
    url: str = Field(
        ..., min_length=1, max_length=512, description="URL RSS-ленты/сайта или @username канала"
    )
    enabled: bool = Field(default=True, description="Флаг активности источника при парсинге")


class SourceUpdate(BaseModel):
    """Схема частичного обновления существующего источника новостей."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    url: str | None = Field(default=None, min_length=1, max_length=512)
    enabled: bool | None = None


class SourceOut(BaseModel):
    """Схема отображения информации об источнике новостей."""

    id: int
    type: SourceType
    name: str
    url: str
    enabled: bool

    model_config = ConfigDict(from_attributes=True)


class KeywordCreate(BaseModel):
    """Схема добавления нового ключевого слова для фильтрации."""

    word: str = Field(..., min_length=1, max_length=100, description="Ключевое слово или фраза")


class KeywordOut(BaseModel):
    """Схема отображения ключевого слова."""

    id: int
    word: str

    model_config = ConfigDict(from_attributes=True)


class NewsItemOut(BaseModel):
    """Схема отображения собранной новости."""

    id: str
    title: str
    url: str | None
    summary: str
    source: str
    published_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PostOut(BaseModel):
    """Схема отображения сгенерированного поста и статуса его публикации."""

    id: int
    news_id: str
    generated_text: str
    published_at: datetime | None
    status: PostStatus
    error_message: str | None

    model_config = ConfigDict(from_attributes=True)


class GenerateRequest(BaseModel):
    """Схема запроса на ручную генерацию поста через AI."""

    news_id: str | None = Field(
        default=None,
        description="ID новости из БД (если не указан — берётся последняя необработанная новость)",
    )


class CollectTarget(StrEnum):
    """Варианты выбора источников при ручном запуске сбора новостей."""

    ALL = "all"
    SITE = "site"
    TG = "tg"


class CollectRequest(BaseModel):
    """Схема запроса для ручного запуска фонового сбора новостей."""

    # По умолчанию собираем только RSS-сайты, если явно не передано иное,
    #  либо можно указать "all" для запуска обеих очередей одновременно.
    target: CollectTarget = Field(
        default=CollectTarget.SITE,
        description="Тип источников для сбора: site (RSS/сайты), tg (Telegram) или all (все)",
    )


class CollectResponse(BaseModel):
    """Схема ответа с идентификаторами поставленных в очередь задач Celery."""

    status: str = Field(default="queued", description="Статус постановки задач в брокер")
    target: CollectTarget = Field(..., description="Запрошенный режим сбора")
    task_ids: dict[str, str] = Field(
        ...,
        description="Словарь {имя_очереди: celery_task_id} для отслеживания выполнения",
    )
