FROM python:3.12-slim

# Копируем uv из официального образа
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Настройки Python, uv и добавление .venv/bin в PATH для прямого вызова uvicorn, alembic и celery
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Системные библиотеки для работы драйверов PostgreSQL
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Сначала копируем файлы зависимостей для кэширования Docker-слоя
COPY pyproject.toml uv.lock ./

# Устанавливаем зависимости в /app/.venv внутри образа
RUN uv sync --frozen --no-dev --no-install-project

# Копируем исходный код проекта и миграции
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini celery_worker.py README.md ./

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
