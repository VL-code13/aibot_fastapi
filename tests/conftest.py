"""Фикстуры pytest для тестирования слоя данных и моделей БД в изоляции."""

from collections.abc import AsyncGenerator
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from app.database import Base
import app.models  # noqa: F401 — регистрируем все ORM-модели в Base.metadata


@pytest.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Создаёт изолированную in-memory БД для каждого теста."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async with session_factory() as session:
        yield session

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()
