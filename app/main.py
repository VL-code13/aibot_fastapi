"""Точка входа веб-приложения FastAPI."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from app import models  # noqa: F401 — гарантируем регистрацию всех моделей в Base.metadata
from app.api.endpoints import router as api_router
from app.config import settings
from app.database import Base, engine
from app.logging_config import setup_logging

# Инициализируем логирование до создания приложения
setup_logging(debug=settings.DEBUG)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    """Управляет жизненным циклом приложения: создаёт таблицы БД при старте."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()


app = FastAPI(
    title="AI Telegram Post Generator",
    description="API для сбора новостей, генерации постов через AI и публикации в Telegram",
    version="0.1.0",
    lifespan=lifespan,
)


@app.exception_handler(IntegrityError)
async def integrity_error_handler(_request: Request, _exc: IntegrityError) -> JSONResponse:
    """Преобразует ошибки уникальности БД в безопасный ответ HTTP 400."""
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"detail": "Запись с такими уникальными параметрами уже существует"},
    )


app.include_router(api_router)
