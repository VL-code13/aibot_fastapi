FROM python:3.12-slim

# Копируем uv из официального образа
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Настройки Python и uv
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Устанавливаем системные зависимости (для сборки/работы psycopg2 и др.)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Сначала копируем только файлы зависимостей (для кэширования слоя)
COPY pyproject.toml uv.lock ./

# Устанавливаем зависимости в системное окружение контейнера (без создания лишнего .venv)
RUN uv sync --frozen --no-dev --no-install-project

# Копируем исходный код проекта
COPY app ./app
COPY celery_worker.py ./

# По умолчанию запускаем FastAPI (в docker-compose сможем переопределять команду для Celery)
CMD ["uv", "run", "--no-sync", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
