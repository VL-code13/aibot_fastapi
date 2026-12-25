"""ORM-модели базы данных для хранения источников, фильтров, новостей и постов."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class SourceType(enum.StrEnum):
    """Типы поддерживаемых источников новостей."""

    SITE = "site"
    TG = "tg"


class PostStatus(enum.StrEnum):
    """Жизненный цикл сгенерированного поста."""

    NEW = "new"
    GENERATED = "generated"
    PUBLISHING = "publishing"  # промежуточный статус блокировки воркера
    PUBLISHED = "published"
    FAILED = "failed"


class Source(Base):
    """Модель источника новостей (веб-сайт/RSS или публичный Telegram-канал)."""

    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    type: Mapped[SourceType] = mapped_column(Enum(SourceType), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(String(512), unique=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class Keyword(Base):
    """Модель ключевого слова для фильтрации релевантных новостей."""

    __tablename__ = "keywords"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    word: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)


class NewsItem(Base):
    """Модель собранной новости с защитой от дублей по SHA-256 хешу контента."""

    __tablename__ = "news_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    content_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(255), nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    posts: Mapped[list["Post"]] = relationship("Post", back_populates="news_item")


class Post(Base):
    """Модель поста, сгенерированного нейросетью на основе новости для публикации."""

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
