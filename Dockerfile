# Базовый образ Python 3.12 (slim — минимальный набор системных пакетов без лишних утилит)
FROM python:3.12-slim

# Копируем бинарник uv из официального образа Astral для быстрой воспроизводимой установки
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Настройки среды:
# - PYTHONUNBUFFERED=1 — мгновенный вывод логов FastAPI и Celery в docker logs
# - PYTHONDONTWRITEBYTECODE=1 — не создаём .pyc-файлы при работе от appuser
# - PATH="/app/.venv/bin:$PATH" — команды uvicorn и celery доступны напрямую без uv run
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Создаём непривилегированного системного пользователя и группу (принцип наименьших привилегий)
RUN groupadd --system --gid 1001 appgroup && \
    useradd --system --uid 1001 --gid appgroup --create-home appuser

# Копируем файлы зависимостей (и uv, и классический requirements.txt) для кэширования слоёв Docker
COPY pyproject.toml uv.lock* requirements.txt ./

# Создаём виртуальное окружение /app/.venv и устанавливаем зависимости:
# если есть uv.lock — используем детерминированный uv sync без dev-пакетов;
# иначе — ставим зависимости из requirements.txt.
RUN uv venv /app/.venv && \
    if [ -f uv.lock ]; then \
        uv sync --frozen --no-dev --no-install-project; \
    else \
        uv pip install --no-cache -r requirements.txt; \
    fi

# Копируем исходный код проекта и назначаем владельцем непривилегированного appuser
COPY --chown=appuser:appgroup . .

# Доустанавливаем сам локальный пакет и фиксируем права appuser на /app
RUN if [ -f uv.lock ]; then \
        uv sync --frozen --no-dev; \
    fi && \
    chown -R appuser:appgroup /app

# Переключаемся с root на appuser перед запуском приложения и фоновых воркеров
USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]