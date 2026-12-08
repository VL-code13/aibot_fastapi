"""Централизованная настройка логирования для FastAPI и воркеров Celery."""

import logging
import sys


def setup_logging(debug: bool = False) -> None:
    """Настраивает базовое логирование для всего приложения."""
    log_level = logging.DEBUG if debug else logging.INFO

    # Формат логов: время - имя модуля - уровень - сообщение
    log_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

    logging.basicConfig(
        level=log_level,
        format=log_format,
        handlers=[
            logging.StreamHandler(sys.stdout),
        ],
        force=True,  # Перезаписываем настройки, если Uvicorn или Celery уже успели их задать
    )

    # Уменьшаем уровень шума от сторонних библиотек в продакшн-логах
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("openai").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)
