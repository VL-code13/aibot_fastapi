"""Точка входа Celery Worker и конфигурация периодического расписания Celery Beat."""


from  celery import Celery
from app.config import settings

celery_app = Celery(
    "aibot",
    broker_url=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=["app.tasks"]
)

celery_app.conf.update(
    timezone="UTC",
    enable_utc=True,
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    beat_schedule={
        "colllect-news-every-30-minutes": {
            "task": "app.tasks.collect_news_task",
            "schedule": 30 * 60 # каждые 30 минут
        },
    },
)