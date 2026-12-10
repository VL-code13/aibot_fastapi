"""Точка входа веб-приложения FastAPI с настройками безопасности и обработкой ошибок."""

import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from app.api.endpoints import router as api_router
from app.config import settings
from app.database import engine
from app.logging_config import setup_logging

# Инициализируем единый формат логирования до создания экземпляра FastAPI
setup_logging(debug=settings.DEBUG)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    """Управляет жизненным циклом приложения: проверяет конфигурацию и закрывает пул БД."""
    if not settings.DEBUG and not settings.API_SECRET_KEY:
        logger.warning(
            "ВНИМАНИЕ: DEBUG=False, но API_SECRET_KEY не задан. "
            "Модифицирующие эндпоинты (POST/PATCH/DELETE) доступны без авторизации!"
        )
    yield
    await engine.dispose()


# В продакшне (DEBUG=False) отключаем публичный Swagger UI и схему OpenAPI,
# чтобы не раскрывать структуру внутренних эндпоинтов.
app = FastAPI(
    title="AI Telegram Post Generator",
    description="API для сбора новостей, генерации постов через AI и публикации в Telegram",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None,
    openapi_url="/openapi.json" if settings.DEBUG else None,
)


@app.middleware("http")
async def add_security_headers(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Добавляет базовые HTTP-заголовки безопасности ко всем ответам API."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    return response


@app.exception_handler(IntegrityError)
async def integrity_error_handler(_request: Request, _exc: IntegrityError) -> JSONResponse:
    """Преобразует ошибки нарушения уникальности БД в безопасный ответ HTTP 400."""
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"detail": "Запись с такими уникальными параметрами уже существует"},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Перехватывает непредвиденные исключения, логирует стектрейс и скрывает детали от клиента."""
    logger.exception(
        "Необработанная ошибка при обработке %s %s: %s", request.method, request.url, exc
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Внутренняя ошибка сервера"},
    )


@app.get("/health", tags=["system"])
async def healthcheck() -> dict[str, str]:
    """Легковесная проверка доступности веб-сервера для Docker/мониторинга."""
    return {"status": "ok"}


app.include_router(api_router)
