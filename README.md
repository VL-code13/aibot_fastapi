# AI Telegram Post Generator (`aibot_fastapi`)

Автоматизированный асинхронный сервис для сбора новостей из веб-источников (RSS/Atom) и публичных Telegram-каналов, фильтрации по языку и ключевым словам, генерации постов с помощью OpenAI API и публикации в Telegram-канал (через Bot API `@BotFather`, клиентский Telethon или в режиме `TELEGRAM_DRY_RUN`).

---

## Архитектура и ключевые инженерные решения

```text
┌───────────────────┐      HTTP / REST (X-API-Key)      ┌────────────────────────────┐
│  Клиент / Swagger │ ────────────────────────────────► │  FastAPI (app/main.py)     │
└───────────────────┘                                   │  • CRUD источников и слов  │
                                                        │  • /api/collect/, /generate │
                                                        │  • /health, /posts/errors   │
                                                        └─────────────┬──────────────┘
                                                                      │
┌───────────────────┐      Расписание (Celery Beat)                   ▼
│   Celery Beat     │ ────────────────────────────────► ┌────────────────────────────┐
│  • Сбор (30 мин)  │                                   │   RabbitMQ (Broker)        │
│  • Очистка (03:00)│                                   │  • default (сайты, AI, TG) │
└───────────────────┘                                   │  • collect_telegram (c=1)  │
                                                        └──────┬──────────────┬──────┘
                                                               │              │
                       ┌───────────────────────────────────────┘              │
                       ▼                                                      ▼
        ┌─────────────────────────────┐                        ┌─────────────────────────────┐
        │   Celery Worker (default)   │                        │ Celery Worker (tg, c=1)     │
        │  • RSS парсер (httpx)       │                        │  • Telethon MTProto парсер  │
        │  • OpenAI генерация (chain) │                        │  • Изоляция сессии (.session)│
        │  • Публикация в Telegram    │                        └──────────────┬──────────────┘
        └──────────────┬──────────────┘                                       │
                       │                                                      │
                       ▼                                                      ▼
        ┌─────────────────────────────┐                        ┌─────────────────────────────┐
        │   PostgreSQL 16 (Async)     │                        │   Redis 7 (Result Backend)  │
        │  • SQLAlchemy 2.0 + Alembic │                        │  • Состояния celery.chain   │
        │  • SHA-256 дедупликация     │                        └─────────────────────────────┘
        └─────────────────────────────┘
```

* **Гибридный брокер задач (RabbitMQ + Redis):** RabbitMQ обеспечивает надёжную доставку сообщений с подтверждением после выполнения (`acks_late`), а Redis хранит промежуточные результаты цепочек `celery.chain`.
* **Изоляция сессии Telethon:** парсинг Telegram-каналов вынесен в отдельную очередь `collect_telegram` с `concurrency=1`, что исключает блокировку файла сессии SQLite (`database is locked`).
* **Гибкая стратегия публикации в Telegram:** поддерживаются отправка через официального бота (`TG_BOT_TOKEN` от `@BotFather` без необходимости регистрации на `my.telegram.org`), клиентский MTProto (`Telethon`) и режим отладки (`TELEGRAM_DRY_RUN=True`).
* **Безопасность приложения и инфраструктуры:**
  * Опциональная авторизация модифицирующих запросов (`POST`, `PATCH`, `DELETE`) по заголовку `X-API-Key` (`secrets.compare_digest`).
  * Защита от **SSRF** при добавлении источников (блокировка `localhost`, внутренних имён Docker и приватных IP-диапазонов).
  * Защита от **Prompt Injection** при AI-генерации (изоляция входного текста новости в XML-тегах `<news_content>...</news_content>` и санитизация закрывающих тегов).
  * Отключение публичной документации (`/docs`, `/openapi.json`) в продакшн-режиме (`DEBUG=False`), добавление HTTP Security Headers.
  * Запуск Docker-контейнеров от непривилегированного пользователя `appuser` (`UID 1001`) и привязка портов БД, RabbitMQ и Redis исключительно к `127.0.0.1`.
* **Контроль роста базы данных:** ежедневная фоновая задача Celery Beat в 03:00 UTC удаляет устаревшие новости и посты старше `DEDUP_TTL_DAYS` дней.

---

## Технологический стек

* **Web API:** FastAPI, Pydantic v2, Uvicorn
* **База данных и миграции:** PostgreSQL 16, SQLAlchemy 2.0 (`asyncpg`), Alembic
* **Очередь задач и планировщик:** Celery 5, Celery Beat, RabbitMQ 3, Redis 7
* **AI-генерация:** OpenAI API (`AsyncOpenAI`)
* **Интеграция с Telegram:** Bot API (`httpx`), Telethon (MTProto)
* **Парсинг и фильтрация:** `httpx`, `feedparser`, `langdetect`
* **Управление зависимостями и качество кода:** `uv`, `requirements.txt`, `pytest`, `pytest-cov`, `ruff`, `flake8`

---

## Структура проекта

```text
aibot_fastapi/
├── .github/
│   └── workflows/
│       └── ci.yml               # CI/CD пайплайн GitHub Actions (ruff, flake8, pytest)
├── alembic/                     # Асинхронные миграции базы данных (Alembic)
├── app/
│   ├── ai/
│   │   ├── generator.py         # Сервис генерации и сохранения постов (GENERATED / FAILED)
│   │   └── openai_client.py     # Клиент OpenAI API с защитой от Prompt Injection
│   ├── api/
│   │   ├── endpoints.py         # REST API эндпоинты (X-API-Key, ручной сбор и генерация)
│   │   └── schemas.py           # Pydantic-схемы валидации и фильтр от SSRF
│   ├── news_parser/
│   │   ├── service.py           # Общая фильтрация (свежесть, язык, слова) и дедупликация
│   │   ├── sites.py             # Асинхронный RSS/Atom парсер с retry и очисткой UTM-меток
│   │   └── telegram.py          # Парсер публичных Telegram-каналов (Telethon)
│   ├── telegram/
│   │   ├── bot.py               # Фабрика клиента Telethon (create_telegram_client)
│   │   └── publisher.py         # Публикация постов (Bot API / Telethon / Dry Run)
│   ├── config.py                # Конфигурация приложения (pydantic-settings)
│   ├── database.py              # Асинхронный движок, сессии SQLAlchemy и откат транзакций
│   ├── logging_config.py        # Единая настройка логирования
│   ├── main.py                  # Точка входа FastAPI, Security Headers, /health
│   ├── models.py                # ORM-модели: Source, Keyword, NewsItem, Post
│   ├── tasks.py                 # Фоновые задачи Celery, цепочки и очистка БД по TTL
│   └── utils.py                 # Очистка HTML, канонизация URL, SHA-256 хеш, фильтры
├── tests/                       # Модульные и интеграционные тесты (pytest)
├── alembic.ini                  # Конфигурация Alembic
├── celery_worker.py             # Настройка Celery Worker, очередей RabbitMQ и Beat
├── docker-compose.yml           # Оркестрация API, PostgreSQL, RabbitMQ, Redis, Worker и Beat
├── Dockerfile                   # Образ Python 3.12 (пользователь appuser, uv / pip)
├── Makefile                     # Команды разработки, тестирования, линтинга и экспорта
├── pyproject.toml               # Конфигурация проекта и зависимостей (uv / ruff)
├── uv.lock                      # Lock-файл точных версий пакетов для uv
└── requirements.txt             # Актуальный список зависимостей для стандартного pip
```

---

## Быстрый старт

### 1. Подготовка переменных окружения

Склонируйте репозиторий и создайте файл `.env` на основе шаблона `.env.example`:

```bash
git clone https://github.com/VL-code13/aibot_fastapi.git
cd aibot_fastapi
cp .env.example .env
```

Заполните в `.env` ключевые параметры:
* `OPENAI_API_KEY` — ваш ключ OpenAI API;
* `TG_TARGET_CHANNEL` — `@username` или числовой ID вашего Telegram-канала;
* `DEBUG=True` — если планируете открывать интерактивную документацию Swagger UI (`/docs`) локально;
* `API_SECRET_KEY` — опциональный секретный ключ для защиты `POST`/`PATCH`/`DELETE` эндпоинтов.

#### Варианты подключения Telegram (выберите подходящий)

* **Вариант А — быстрый запуск через обычного бота (`@BotFather`, рекомендуется для старта):**
  1. Создайте бота в Telegram через **@BotFather** (`/newbot`), скопируйте токен и добавьте бота администратором в целевой канал (`TG_TARGET_CHANNEL`) с правом публикации сообщений.
  2. Укажите `TG_BOT_TOKEN` в `.env` (файл `.session` и регистрация приложения на `my.telegram.org` в этом режиме не требуются).
  3. Для проверки всего конвейера без реальной отправки сообщений в сеть можно установить `TELEGRAM_DRY_RUN=true`.

* **Вариант Б — пользовательский клиент Telethon (нужен для парсинга публичных TG-каналов):**
  Если в `.env` оставлен пустой `TG_BOT_TOKEN=`, публикация и сбор новостей из Telegram-каналов работают через MTProto-клиент. Создайте файл сессии `aibot_session.session` и назначьте права пользователю `1001:1001` (`appuser` в Docker):

  ```bash
  uv run python -c "
  import asyncio
  from app.telegram.bot import create_telegram_client

  async def auth():
      client = create_telegram_client()
      await client.start()
      me = await client.get_me()
      print(f'Авторизован как: {me.first_name} (@{me.username})')
      await client.disconnect()

  asyncio.run(auth())
  "
  sudo chown 1001:1001 aibot_session.session
  ```

### 2. Запуск всего стека через Docker Compose (рекомендуемый способ)

```bash
# Сборка образов и запуск всех сервисов в фоновом режиме
docker compose up -d --build

# Применение миграций базы данных (если не выполнилось автоматически при старте)
docker compose exec api alembic upgrade head

# Проверка состояния контейнеров и healthcheck API
docker compose ps
curl http://localhost:8000/health
```

После запуска API доступно по адресу `http://localhost:8000` (Swagger UI при `DEBUG=True` — `http://localhost:8000/docs`).

### 3. Локальный запуск для разработки (через `uv` или стандартный `pip`)

**Установка зависимостей через `uv`:**
```bash
uv sync
```

**Или установка через стандартный `venv` и `requirements.txt`:**
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

**Запуск инфраструктуры и сервисов:**
```bash
# 1. Поднимаем PostgreSQL, RabbitMQ и Redis в Docker
docker compose up -d postgres rabbitmq redis

# 2. Применяем миграции БД и запускаем FastAPI
alembic upgrade head
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# 3. В отдельных терминалах запускаем воркеры и планировщик Celery
celery -A celery_worker.celery_app worker -Q default -c 2 --loglevel=info
celery -A celery_worker.celery_app worker -Q collect_telegram -c 1 --loglevel=info
celery -A celery_worker.celery_app beat --loglevel=info
```

---

## Примеры API-запросов

*(Если в `.env` задан `API_SECRET_KEY`, добавляйте заголовок `-H "X-API-Key: ваш_ключ"` ко всем `POST`/`PATCH`/`DELETE` запросам.)*

### 1. Управление источниками новостей (`/api/sources/`)

Добавить RSS-ленту сайта:
```bash
curl -X POST "http://localhost:8000/api/sources/" \
  -H "Content-Type: application/json" \
  -d '{
    "type": "site",
    "name": "Habr Python",
    "url": "https://habr.com/ru/rss/hubs/python/articles/",
    "enabled": true
  }'
```

Добавить публичный Telegram-канал (требуется активный файл `.session`):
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

### 2. Управление ключевыми словами (`/api/keywords/`)

```bash
curl -X POST "http://localhost:8000/api/keywords/" \
  -H "Content-Type: application/json" \
  -d '{"word": "python"}'
```

### 3. Ручной запуск сбора новостей и AI-генерации

```bash
# Поставить задачи сбора новостей в очереди RabbitMQ (target: all | site | tg)
curl -X POST "http://localhost:8000/api/collect/" \
  -H "Content-Type: application/json" \
  -d '{"target": "site"}'

# Сгенерировать пост для самой свежей необработанной новости
curl -X POST "http://localhost:8000/api/generate/" \
  -H "Content-Type: application/json" \
  -d '{}'
```

### 4. Просмотр новостей, опубликованных постов и журнала ошибок

```bash
curl -X GET "http://localhost:8000/api/news/?limit=10"
curl -X GET "http://localhost:8000/api/posts/?status=published"
curl -X GET "http://localhost:8000/api/posts/errors"
```

---

## Тестирование и контроль качества

В проекте настроены автотесты (`pytest`) и статический анализ кода (`ruff`, `flake8`), которые также автоматически запускаются в **GitHub Actions** при каждом Pull Request и пуше в `main`:

```bash
# Запуск автоформатирования, линтеров и всех тестов одной командой
make check

# Запуск тестов с подробным отчётом о покрытии кода
make cov

# Экспорт актуальных runtime-зависимостей в requirements.txt (без dev-пакетов)
uv export --no-dev --no-hashes -o requirements.txt
```