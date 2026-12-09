"""Модуль инициализации подключения к базе данных PostgreSQL.

Содержит асинхронный движок SQLAlchemy, фабрику сессий `AsyncSessionLocal`,
базовый класс декларативных моделей `Base` и зависимость `get_db` для FastAPI.
"""

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings

engine = create_async_engine(settings.DATABASE_URL, echo=False)
AsyncSessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    """Базовый класс для всех ORM моделей SQLAlchemy."""


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Предоставляет асинхронную сессию БД с гарантированным откатом при ошибке."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
