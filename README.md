# AI Telegram Post Generator

Автоматизированный сервис для сбора новостей из веб-источников (RSS/Atom) и публичных Telegram-каналов, фильтрации по ключевым словам, генерации постов с помощью OpenAI API и отложенной публикации в Telegram-канал через Telethon.

## Технологический стек

- **Web API:** FastAPI, Pydantic v2, Uvicorn
- **База данных:** PostgreSQL 16, SQLAlchemy 2.0 (asyncpg)
- **Очередь задач и планировщик:** Celery 5, Celery Beat, Redis 7
- **AI-генерация:** OpenAI API (`AsyncOpenAI`)
- **Интеграция с Telegram:** Telethon
- **Парсинг и HTTP:** `httpx`, `feedparser`
- **Инструменты разработки:** `uv`, `pytest`, `ruff`, `flake8`

## Структура проекта

```text
aibot_fastapi/
├── app/
│   ├── ai/
│   │   ├── generator.py         # Сервис формирования промптов и сохранения постов
│   │   └── openai_client.py     # Асинхронный клиент OpenAI API с обработкой ошибок
│   ├── api/
│   │   ├── endpoints.py         # CRUD-эндпоинты и ручная генерация /api/generate/
│   │   └── schemas.py           # Pydantic-схемы валидации и сериализации
│   ├── news_parser/
│   │   ├── sites.py             # Асинхронный парсер RSS/Atom лент
│   │   └── telegram.py          # Парсер публичных Telegram-каналов (Telethon)
│   ├── telegram/
│   │   ├── bot.py               # Инициализация клиента Telethon
│   │   └── publisher.py         # Публикация постов в целевой канал
│   ├── config.py                # Настройки приложения (pydantic-settings)
│   ├── database.py              # Асинхронный движок и сессии SQLAlchemy
│   ├── main.py                  # Точка входа FastAPI и lifespan БД
│   ├── models.py                # ORM-модели: Source, Keyword, NewsItem, Post
│   ├── tasks.py                 # Фоновые задачи Celery
│   └── utils.py                 # Очистка HTML, SHA-256 дедупликация, фильтрация
├── tests/                       # Модульные и интеграционные тесты (pytest)
├── celery_worker.py             # Конфигурация Celery Worker и Celery Beat (каждые 30 мин)
├── docker-compose.yml           # Оркестрация API, PostgreSQL, Redis, Worker и Beat
├── Dockerfile                   # Образ приложения на Python 3.12
├── Makefile                     # Команды разработки, тестирования и линтинга
├── pyproject.toml               # Зависимости и настройки проекта (uv / ruff)
└── requirements.txt             # Экспортированные зависимости