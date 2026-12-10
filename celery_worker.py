"""Конфигурация Celery: гибридный брокер (RabbitMQ + Redis) и маршрутизация очередей."""

from celery import Celery
from celery.schedules import crontab

from app.config import settings
from app.logging_config import setup_logging

setup_logging(debug=settings.DEBUG)

celery_app = Celery(
    "aibot",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.REDIS_URL,
    include=["app.tasks"],
)

celery_app.conf.update(
    timezone="UTC",
    enable_utc=True,
    # Безопасная сериализация: запрещаем pickle, работаем только через JSON.
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    # Надёжность доставки: RabbitMQ удалит задачу из очереди только после её завершения.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    result_expires=3600,
    # Очередь по умолчанию для всех задач (совпадает с -Q default в docker-compose.yml).
    task_default_queue="default",
    # Маршрутизация: изолируем задачи чтения Telegram в отдельную однопоточную очередь.
    task_routes={
        "app.tasks.collect_telegram_task": {"queue": "collect_telegram"},
    },
    # Расписание Celery Beat: периодический сбор новостей и ежедневная очистка старых записей.
    beat_schedule={
        "collect-sites-periodic": {
            "task": "app.tasks.collect_sites_task",
            "schedule": crontab(minute=f"*/{settings.COLLECT_INTERVAL_MINUTES}"),
        },
        "collect-telegram-periodic": {
            "task": "app.tasks.collect_telegram_task",
            "schedule": crontab(minute=f"*/{settings.COLLECT_INTERVAL_MINUTES}"),
        },
        # Запускаем очистку устаревших новостей и постов раз в сутки в 03:00 UTC.
        "cleanup-old-records-daily": {
            "task": "app.tasks.cleanup_old_records_task",
            "schedule": crontab(hour=3, minute=0),
        },
    },
)