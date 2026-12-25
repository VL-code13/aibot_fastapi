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


class SourceCreate(BaseModel):
    """Схема создания нового источника новостей с защитой от SSRF."""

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


class KeywordUpdate(BaseModel):
    """Схема обновления существующего ключевого слова."""

    word: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="Новое ключевое слово или фраза",
    )
