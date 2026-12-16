"""Pydantic-схемы для валидации запросов и сериализации ответов REST API."""

import ipaddress
from datetime import datetime
from enum import StrEnum
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models import PostStatus, SourceType

# Зарезервированные локальные домены, обращение к которым из парсера запрещено (защита от SSRF).
_FORBIDDEN_HOSTS = frozenset({"localhost", "localhost.localdomain", "0.0.0.0"})


def validate_safe_source_url(raw_url: str, source_type: SourceType | None = None) -> str:
    """Проверяет адрес источника и блокирует обращения к локальной и внутренней Docker-сети."""
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError("URL или username источника не может быть пустым")

    # Для Telegram-каналов допускаем короткий формат @channel_name без проверки HTTP-хоста.
    if source_type == SourceType.TG and cleaned.startswith("@"):
        if len(cleaned) < 2 or " " in cleaned:
            raise ValueError("Некорректный формат Telegram username (ожидается @channel_name)")
        return cleaned

    # Разбираем строку на компоненты URL: схему (http/https), сетевой адрес (netloc) и путь.
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()

    # Разрешаем только веб-протоколы HTTP/HTTPS (блокируем file://, ftp://, gopher:// и т.д.).
    if scheme not in ("http", "https"):
        raise ValueError("URL сайта должен начинаться с http:// или https://")

    if not hostname:
        raise ValueError("В URL отсутствует имя хоста (домен)")

    # Блокируем явные локальные имена (localhost) и внутренние домены .local / .internal.
    if hostname in _FORBIDDEN_HOSTS or hostname.endswith((".local", ".internal", ".localhost")):
        raise ValueError("Указание локальных или внутренних адресов запрещено (SSRF protection)")

    # Проверяем, не передан ли вместо домена числовой IPv4/IPv6 адрес.
    try:
        ip_obj = ipaddress.ip_address(hostname)
    except ValueError:
        # Это не IP-адрес, а доменное имя. В публичном домене обязана быть точка (example.com).
        # Имена без точки (например, "rabbitmq" или "postgres") — это имена контейнеров Docker.
        if "." not in hostname:
            raise ValueError(
                "Домен должен содержать точку; внутренние имена сервисов запрещены"
            ) from None
        return cleaned

    # Если передан IP-адрес, разрешаем только публичные маршрутизируемые адреса в интернете
    # (блокируем 127.0.0.1, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.169.254 и др.).
    if not ip_obj.is_global:
        raise ValueError("Приватные и локальные IP-адреса запрещены (SSRF protection)")

    return cleaned


class KeywordCreate(BaseModel):
    """Схема добавления нового ключевого слова для фильтрации."""

    word: str = Field(..., min_length=1, max_length=100, description="Ключевое слово или фраза")


class KeywordOut(BaseModel):
    """Схема отображения ключевого слова."""

    id: int
    word: str

    model_config = ConfigDict(from_attributes=True)


def _normalize_stop_words(words: list[str] | None) -> list[str] | None:
    """Приводит список стоп-слов к нижнему регистру и убирает пустые строки и дубликаты."""
    if words is None:
        return None
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in words:
        normalized = item.strip().lower()
        if normalized and normalized not in seen:
            seen.add(normalized)
            cleaned.append(normalized)
    return cleaned


class TopicProfileCreate(BaseModel):
    """Схема создания тематического пресета (профиля) с набором слов и правил публикации."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=120,
        description="Уникальное название тематического профиля (например, 'ИТ и AI')",
    )
    keyword_ids: list[int] = Field(
        default_factory=list,
        description="Список ID ключевых слов из справочника /api/keywords/",
    )
    exclude_keywords: list[str] = Field(
        default_factory=list,
        description="Список стоп-слов (например, ['вакансия', 'вебинар']), отсекающих шум",
    )
    hashtag: str | None = Field(
        default=None,
        max_length=100,
        description="Хэштег рубрики для постов этого профиля (например, '#AI')",
    )
    custom_prompt: str | None = Field(
        default=None,
        description="Индивидуальный системный промпт для стиля генерации постов профиля",
    )
    target_channel: str | None = Field(
        default=None,
        max_length=255,
        description="Опциональный канал/супергруппа для маршрутизации постов этого профиля",
    )
    enabled: bool = Field(default=True, description="Флаг активности тематического профиля")

    @field_validator("exclude_keywords")
    @classmethod
    def clean_exclude_keywords(cls, value: list[str]) -> list[str]:
        """Очищает и нормализует список стоп-слов перед сохранением."""
        return _normalize_stop_words(value) or []


class TopicProfileUpdate(BaseModel):
    """Схема частичного обновления (PATCH) тематического пресета."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    keyword_ids: list[int] | None = None
    exclude_keywords: list[str] | None = None
    hashtag: str | None = Field(default=None, max_length=100)
    custom_prompt: str | None = None
    target_channel: str | None = Field(default=None, max_length=255)
    enabled: bool | None = None

    @field_validator("exclude_keywords")
    @classmethod
    def clean_exclude_keywords(cls, value: list[str] | None) -> list[str] | None:
        """Нормализует стоп-слова при частичном обновлении пресета."""
        return _normalize_stop_words(value)


class TopicProfileOut(BaseModel):
    """Схема отображения тематического пресета вместе с привязанными ключевыми словами."""

    id: int
    name: str
    keywords: list[KeywordOut]
    exclude_keywords: list[str]
    hashtag: str | None
    custom_prompt: str | None
    target_channel: str | None
    enabled: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class SourceCreate(BaseModel):
    """Схема создания нового источника новостей с защитой от SSRF и привязкой к пресету."""

    profile_id: int | None = Field(
        default=None,
        description="ID тематического профиля (если None — используется общий список слов)",
    )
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

    @model_validator(mode="after")
    def check_safe_url(self) -> "SourceCreate":
        """Валидирует URL с учётом типа источника (site или tg) сразу после разбора полей."""
        self.url = validate_safe_source_url(self.url, source_type=self.type)
        return self


class SourceUpdate(BaseModel):
    """Схема частичного обновления существующего источника новостей."""

    profile_id: int | None = None
    name: str | None = Field(default=None, min_length=1, max_length=255)
    url: str | None = Field(default=None, min_length=1, max_length=512)
    enabled: bool | None = None

    @field_validator("url")
    @classmethod
    def check_updated_url(cls, value: str | None) -> str | None:
        """Если при PATCH передан новый URL, проверяем его на отсутствие SSRF-угроз."""
        if value is None:
            return None
        cleaned = value.strip()
        if cleaned.startswith("@"):
            return validate_safe_source_url(cleaned, source_type=SourceType.TG)
        return validate_safe_source_url(cleaned, source_type=SourceType.SITE)


class SourceOut(BaseModel):
    """Схема отображения информации об источнике новостей."""

    id: int
    profile_id: int | None
    type: SourceType
    name: str
    url: str
    enabled: bool
    consecutive_failures: int = 0
    last_error: str | None = None

    model_config = ConfigDict(from_attributes=True)


class NewsItemOut(BaseModel):
    """Схема отображения собранной новости."""

    id: str
    profile_id: int | None = None
    title: str
    url: str | None
    summary: str
    source: str
    image_url: str | None = None
    importance_score: int | None = None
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


class CollectTarget(StrEnum):
    """Варианты выбора источников при ручном запуске сбора новостей."""

    ALL = "all"
    SITE = "site"
    TG = "tg"


class CollectRequest(BaseModel):
    """Схема запроса для ручного запуска фонового сбора новостей."""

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


class GenerateRequest(BaseModel):
    """Схема запроса для ручной генерации поста через AI."""

    news_id: str | None = Field(
        default=None,
        description="UUID конкретной новости; если не задан, берётся последняя необработанная",
    )


class SourceCandidateOut(BaseModel):
    """Схема одного проверенного кандидата в источники, предложенного AI."""

    index: int = Field(..., description="Порядковый индекс кандидата в текущей пачке (0..N-1)")
    name: str
    type: SourceType
    url: str
    reason: str
    meta: str


class SourceDiscoverRequest(BaseModel):
    """Схема запуска новой сессии AI-поиска или запроса следующей пачки из N источников."""

    query: str | None = Field(
        default=None,
        min_length=3,
        max_length=1000,
        description="Текстовое описание требований к источникам (обязательно для новой сессии)",
    )
    type: SourceType = Field(
        default=SourceType.SITE,
        description="Тип искомых источников: site (RSS-сайты) или tg (Telegram-каналы)",
    )
    limit: int = Field(
        default=5,
        ge=1,
        le=15,
        description="Количество (N) уникальных проверенных источников в одной выдаче",
    )
    profile_id: int | None = Field(
        default=None,
        description="ID тематического профиля, к которому будут привязаны выбранные источники",
    )
    session_id: str | None = Field(
        default=None,
        description="ID существующей сессии для получения следующей пачки (more=True)",
    )
    more: bool = Field(
        default=False,
        description="Если True и передан session_id — подобрать ещё N новых источников",
    )


class SourceDiscoverResponse(BaseModel):
    """Схема ответа с пачкой из N проверенных уникальных кандидатов."""

    session_id: str
    query: str
    type: SourceType
    limit: int
    profile_id: int | None
    candidates: list[SourceCandidateOut]


class SourceDiscoverCommitRequest(BaseModel):
    """Схема подтверждения выбранных источников из сессии AI-поиска."""

    selected_indices: list[int] = Field(
        ...,
        description="Список индексов (0..N-1) выбранных кандидатов для добавления в базу",
    )
    collect_now: bool = Field(
        default=False,
        description="Если True — сразу запустить фоновый сбор новостей после сохранения источников",
    )


class SourceDiscoverCommitResponse(BaseModel):
    """Схема результата сохранения выбранных источников из сессии AI-поиска."""

    session_id: str
    added_sources: list[SourceOut]
    collection_queued: bool
    task_id: str | None = None
