"""ORM-модели базы данных приложения (SQLAlchemy 2.0)."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class SourceType(enum.StrEnum):
    """Тип источника новостей: веб-сайт (RSS/Atom) или публичный Telegram-канал."""

    SITE = "site"
    TG = "tg"


class PostStatus(enum.StrEnum):
    """Жизненный цикл сгенерированного поста."""

    NEW = "new"
    GENERATED = "generated"
    PUBLISHED = "published"
    FAILED = "failed"


# Ассоциативная таблица связи многие-ко-многим между пресетами и ключевыми словами.
# Позволяет переиспользовать одно ключевое слово (например, "python") в разных профилях без дублей.
topic_profile_keywords = Table(
    "topic_profile_keywords",
    Base.metadata,
    Column(
        "profile_id",
        Integer,
        ForeignKey("topic_profiles.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "keyword_id",
        Integer,
        ForeignKey("keywords.id", ondelete="CASCADE"),
        primary_key=True,
    ),
)


class TopicProfile(Base):
    """Тематический пресет (профиль) с набором ключевых слов, стоп-слов и правилами публикации."""

    __tablename__ = "topic_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    # Уникальное человекочитаемое название пресета (например, "ИТ и AI" или "Финансы")
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False, index=True)
    # Список стоп-слов (вакансии, реклама, вебинары) — отсекаются до обращения к нейросети
    exclude_keywords: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    # Индивидуальный хэштег рубрики (например, "#AI"), добавляется к постам этого профиля
    hashtag: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Кастомный системный промпт для тональности постов именно этого профиля
    custom_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Целевой Telegram-канал (@channel или chat_id); если None — используется глобальный из .env
    target_channel: Mapped[str | None] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Связь с разрешёнными ключевыми словами из общего справочника keywords
    keywords: Mapped[list["Keyword"]] = relationship(
        "Keyword",
        secondary=topic_profile_keywords,
        back_populates="profiles",
        lazy="selectin",
    )
    # Связь с источниками, закреплёнными за этим тематическим профилем
    sources: Mapped[list["Source"]] = relationship(
        "Source",
        back_populates="profile",
    )


class Source(Base):
    """Источник новостей (RSS-лента сайта или публичный Telegram-канал)."""

    __tablename__ = "sources"
    # Один URL можно привязать к разным профилям, но не дублировать внутри одного
    __table_args__ = (UniqueConstraint("profile_id", "url", name="uq_source_profile_url"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    # Привязка к тематическому пресету; NULL означает общий режим фильтрации по всем ключевым словам
    profile_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("topic_profiles.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    type: Mapped[SourceType] = mapped_column(Enum(SourceType), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Счётчик подряд идущих ошибок парсинга для автоматического отключения "сломанных" источников
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    profile: Mapped["TopicProfile | None"] = relationship("TopicProfile", back_populates="sources")


class Keyword(Base):
    """Ключевое слово или фраза для фильтрации релевантных новостей."""

    __tablename__ = "keywords"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    word: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)

    profiles: Mapped[list["TopicProfile"]] = relationship(
        "TopicProfile",
        secondary=topic_profile_keywords,
        back_populates="keywords",
    )


class NewsItem(Base):
    """Собранная и прошедшая дедупликацию новость из внешнего источника."""

    __tablename__ = "news_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # Тематический профиль, по правилам которого была отобрана новость
    profile_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("topic_profiles.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Уникальный SHA-256 хеш от канонического URL или связки "источник + заголовок"
    content_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(255), nullable=False)
    # URL обложки новости (для отправки поста с картинкой через sendPhoto)
    image_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # Оценка важности новости от AI по шкале 1..10 (для маршрутизации в дайджест или срочный пост)
    importance_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    posts: Mapped[list["Post"]] = relationship("Post", back_populates="news_item")
    profile: Mapped["TopicProfile | None"] = relationship("TopicProfile")


class Post(Base):
    """Сгенерированный AI-пост и история его публикации в Telegram."""

    __tablename__ = "posts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    news_id: Mapped[str] = mapped_column(ForeignKey("news_items.id"), nullable=False, index=True)
    generated_text: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[PostStatus] = mapped_column(
        Enum(PostStatus), default=PostStatus.NEW, nullable=False, index=True
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    news_item: Mapped["NewsItem"] = relationship("NewsItem", back_populates="posts")
