# AI-генератор постов для Telegram (`aibot_fastapi`)

Асинхронный микросервисный конвейер для автоматического сбора новостей из RSS-лент и публичных Telegram-каналов, интеллектуальной фильтрации, рерайта с помощью OpenAI API и отложенной публикации в целевой Telegram-канал.

---

## Архитектура и ключевые решения

Проект построен по принципам **слоистой архитектуры (Layered Architecture)** с чётким разделением ответственности:

```text
┌───────────────────┐     ┌───────────────────────────────────────────┐
│   Celery Beat     │────▶│              RabbitMQ (Broker)            │
│ (Планировщик 30м) │     │  Очереди: `default` | `collect_telegram`  │
└───────────────────┘     └─────────────────────┬─────────────────────┘
                                                │
                    ┌───────────────────────────┴───────────────────────────┐
                    ▼                                                       ▼
┌───────────────────────────────────────┐               ┌───────────────────────────────────────┐
│        Worker: default (-c 2)         │               │   Worker: worker-telegram (-c 1)      │
│ • Парсинг RSS/Atom (httpx+feedparser) │               │ • Чтение TG-каналов (Telethon)      │
│ • Генерация постов (OpenAI API)       │               │   (изоляция SQLite-сессии от lock)  │
│ • Публикация в канал (Telethon)       │               └───────────────────┬───────────────────┘
└───────────────────┬───────────────────┘                                   │
                    │         ┌─────────────────────────┐                   │
                    ├────────▶│  Redis (Result Backend) │◀──────────────────┘
                    │         │  Состояние celery.chain │
                    │         └─────────────────────────┘
                    ▼
┌───────────────────────────────────────┐               ┌───────────────────────────────────────┐
│         PostgreSQL 16 (ORM)           │◀──────────────│        FastAPI REST API (/docs)       │
│  sources | keywords | news_items |    │               │  Управление источниками, фильтрами, │
│  posts (State Machine + SHA-256)      │               │  просмотр логов и ручной запуск AI  │
└───────────────────────────────────────┘               └───────────────────────────────────────┘
```

### Применённые инженерные паттерны
* **Гибридный брокер очередей (RabbitMQ + Redis):** RabbitMQ отвечает за надёжную доставку задач с подтверждениями (`task_acks_late=True`, `worker_prefetch_multiplier=1`), а Redis хранит промежуточные результаты цепочек `celery.chain` с автоочисткой по TTL.
* **Изоляция сессии Telethon:** чтение Telegram-каналов вынесено в отдельную очередь `collect_telegram` с одним процессом (`-c 1`), что исключает ошибку `database is locked` при обращении к файлу `.session`.
* **Идемпотентность и дедупликация:**
  * На уровне парсинга повторные новости отсекаются по уникальному индексу `NewsItem.content_hash` (SHA-256 от канонического URL или связки «источник + заголовок»).
  * На уровне публикации повторная отправка блокируется проверкой статуса `PostStatus.PUBLISHED`.
* **Конечный автомат статусов (State Machine):** каждый пост проходит жизненный цикл `new` → `generated` → `published` (либо `failed` с сохранением текста ошибки в `error_message`).
* **Изоляция циклов событий (`asyncio.run`):** фоновые задачи Celery создают собственный пул подключений `AsyncEngine` на время выполнения корутины и корректно закрывают его в блоке `finally`.

---

## Структура проекта

```text
aibot_fastapi/
├── app/
│   ├── main.py                  # Точка входа FastAPI, lifespan и настройка логирования
│   ├── config.py                # Конфигурация (pydantic-settings) с вычисляемыми DSN
│   ├── database.py              # Асинхронный движок SQLAlchemy 2.0 и фабрика сессий
│   ├── models.py                # ORM-модели: Source, Keyword, NewsItem, Post
│   ├── utils.py                 # Очистка HTML, SHA-256 хеширование, языковой и kw-фильтры
│   ├── tasks.py                 # Фоновые задачи Celery и пайплайн chain(generate -> publish)
│   ├── api/
│   │   ├── endpoints.py         # REST API эндпоинты управления и мониторинга
│   │   └── schemas.py           # Pydantic-схемы валидации запросов и ответов
│   ├── news_parser/
│   │   ├── sites.py             # Асинхронный RSS/Atom парсер
│   │   └── telegram.py          # Парсер публичных Telegram-каналов через Telethon
│   ├── ai/
│   │   ├── openai_client.py     # Обёртка над AsyncOpenAI с обработкой rate limits и сбоев
│   │   └── generator.py         # Сервис формирования контекста и сохранения AI-постов
│   └── telegram/
│       ├── bot.py               # Фабрика клиента Telethon
│       └── publisher.py         # Идемпотентная отправка постов в целевой канал
├── tests/                       # Автотесты (pytest + pytest-asyncio)
├── celery_worker.py             # Конфигурация Celery, маршрутизация очередей и расписание Beat
├── docker-compose.yml           # Оркестрация 7 сервисов (API, 2 воркера, Beat, PG, RabbitMQ, Redis)
├── Makefile                     # Команды для линтинга, тестов и экспорта зависимостей
├── pyproject.toml               # Конфигурация проекта, зависимостей и линтеров (ruff, flake8)
├── requirements.txt             # Экспортированные зависимости для совместимости с pip
└── .env.example                 # Шаблон переменных окружения
```

---

## Быстрый старт

### 1. Подготовка окружения и файла сессии Telegram

Скопируйте шаблон переменных окружения и заполните свои ключи (`OPENAI_API_KEY`, `TG_API_ID`, `TG_API_HASH`, `TG_TARGET_CHANNEL`):

```bash
cp .env.example .env
```

Установите зависимости через `uv`:

```bash
uv sync
```

*(Опционально для работы с Telegram)* Создайте файл авторизации `aibot_session.session` перед первым запуском (потребуется один раз ввести номер телефона и код из Telegram):

```bash
uv run python -c "import asyncio; from app.telegram.bot import create_telegram_client; asyncio.run(create_telegram_client().start())"
```

---

### 2. Запуск через Docker Compose (рекомендуемый способ)

Поднимает полный стек: PostgreSQL, RabbitMQ (с веб-интерфейсом на порту `15672`), Redis, FastAPI, два воркера Celery и планировщик Beat:

```bash
docker compose up -d --build
```

Проверка состояния контейнеров:

```bash
docker compose ps
```

* **Swagger UI (документация API):** http://localhost:8000/docs
* **RabbitMQ Management UI:** http://localhost:15672 (логин и пароль из `.env`)

---

### 3. Локальный запуск для разработки (через `uv`)

1. Поднимите инфраструктуру в Docker:
   ```bash
   docker compose up -d postgres rabbitmq redis
   ```
2. В отдельных терминалах запустите API, воркеры и планировщик:
   ```bash
   # Терминал 1: веб-сервер FastAPI
   uv run uvicorn app.main:app --reload

   # Терминал 2: основной воркер (сайты, AI, публикация)
   uv run celery -A celery_worker.celery_app worker -Q default -c 2 --loglevel=info

   # Терминал 3: выделенный воркер Telegram
   uv run celery -A celery_worker.celery_app worker -Q collect_telegram -c 1 --loglevel=info

   # Терминал 4: планировщик Celery Beat
   uv run celery -A celery_worker.celery_app beat --loglevel=info
   ```

---

## Примеры API-запросов (`curl`)

### 1. Управление источниками новостей (`/api/sources/`)

Добавить RSS-ленту:
```bash
curl -X POST "http://localhost:8000/api/sources/" \
  -H "Content-Type: application/json" \
  -d '{
    "type": "site",
    "name": "Habr Python",
    "url": "[https://habr.com/ru/rss/hubs/python/articles/](https://habr.com/ru/rss/hubs/python/articles/)",
    "enabled": true
  }'
```

Добавить публичный Telegram-канал:
```bash
curl -X POST "http://localhost:8000/api/sources/" \
  -H "Content-Type: application/json" \
  -d '{
    "type": "tg",
    "name": "Telegram News",
    "url": "@telegram",
    "enabled": true
  }'
```

Получить список всех источников и временно отключить источник `id=1`:
```bash
curl -X GET "http://localhost:8000/api/sources/"

curl -X PATCH "http://localhost:8000/api/sources/1" \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

---

### 2. Управление ключевыми словами (`/api/keywords/`)

Добавить ключевые слова для фильтрации до обращения к OpenAI:
```bash
curl -X POST "http://localhost:8000/api/keywords/" \
  -H "Content-Type: application/json" \
  -d '{"word": "python"}'

curl -X POST "http://localhost:8000/api/keywords/" \
  -H "Content-Type: application/json" \
  -d '{"word": "ai"}'
```

---

### 3. Просмотр новостей, ручная генерация и мониторинг постов

Посмотреть собранные новости:
```bash
curl -X GET "http://localhost:8000/api/news/?limit=10"
```

Вручную запустить AI-генерацию поста для последней необработанной новости (или по конкретному `news_id`):
```bash
# Для самой свежей необработанной новости
curl -X POST "http://localhost:8000/api/generate/" \
  -H "Content-Type: application/json" \
  -d '{}'

# Для конкретной новости по UUID
curl -X POST "http://localhost:8000/api/generate/" \
  -H "Content-Type: application/json" \
  -d '{"news_id": "вставьте-uuid-новости"}'
```

Посмотреть историю опубликованных постов и журнал ошибок:
```bash
# Все посты (можно фильтровать: ?status=published или ?status=generated)
curl -X GET "http://localhost:8000/api/posts/?status=published"

# Только сбойные посты с диагностикой причин (ошибки OpenAI / Telethon)
curl -X GET "http://localhost:8000/api/posts/errors"
```

---

## Тестирование и контроль качества

В проекте настроены автотесты (`pytest`) и статический анализ кода (`ruff`, `flake8`):

```bash
# Запуск всех линтеров, форматтера и тестов одной командой
make check
```