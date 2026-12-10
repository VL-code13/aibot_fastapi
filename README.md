# AI-генератор постов для Telegram (`aibot_fastapi`)

Асинхронный микросервисный конвейер для автоматического сбора новостей из RSS-лент и публичных Telegram-каналов, интеллектуальной фильтрации, рерайта с помощью OpenAI API и отложенной публикации в целевой Telegram-канал.

---

## Архитектура и ключевые решения

Проект построен по принципам **слоистой архитектуры (Layered Architecture)** с чётким разделением ответственности:

```text
┌───────────────────┐     ┌───────────────────────────────────────────┐
│   Celery Beat     │────▶│              RabbitMQ (Broker)            │
│ (Планировщик 30м  │     │  Очереди: `default` | `collect_telegram`  │
│  + очистка TTL)   │     └─────────────────────┬─────────────────────┘
└───────────────────┘                           │
                    ┌───────────────────────────┴───────────────────────────┐
                    ▼                                                       ▼
┌───────────────────────────────────────┐               ┌───────────────────────────────────────┐
│        Worker: default (-c 2)         │               │   Worker: worker-telegram (-c 1)      │
│ • Парсинг RSS/Atom (httpx+feedparser) │               │ • Чтение TG-каналов (Telethon)      │
│ • Генерация постов (OpenAI API)       │               │   (изоляция SQLite-сессии от lock)  │
│ • Публикация в канал (Telethon)       │               └───────────────────┬───────────────────┘
│ • Ежедневная очистка БД по TTL        │                                   │
└───────────────────┬───────────────────┘                                   │
                    │         ┌─────────────────────────┐                   │
                    ├────────▶│  Redis (Result Backend) │◀──────────────────┘
                    │         │  Состояние celery.chain │
                    │         └─────────────────────────┘
                    ▼
┌───────────────────────────────────────┐               ┌───────────────────────────────────────┐
│         PostgreSQL 16 (ORM)           │◀──────────────│        FastAPI REST API (/docs)       │
│  sources | keywords | news_items |    │               │  Управление источниками, фильтрами, │
│  posts (State Machine + SHA-256)      │               │  ручной запуск и лог ошибок         │
└───────────────────────────────────────┘               └───────────────────────────────────────┘
```

### Применённые инженерные решения и безопасность
* **Гибридный брокер очередей (RabbitMQ + Redis):** RabbitMQ отвечает за надёжную доставку задач с подтверждениями (`task_acks_late=True`, `worker_prefetch_multiplier=1`), а Redis хранит промежуточные результаты цепочек `celery.chain` с автоочисткой по TTL.
* **Изоляция сессии Telethon:** чтение Telegram-каналов вынесено в отдельную однопоточную очередь `collect_telegram` с одним процессом (`-c 1`), что исключает ошибку `database is locked` при обращении к файлу `.session`.
* **Дедупликация и политика хранения (Retention):**
  * На уровне парсинга повторные новости отсекаются по уникальному индексу `NewsItem.content_hash` (SHA-256 от канонического URL без UTM-меток или связки «источник + заголовок»).
  * Ежедневная фоновая задача `cleanup_old_records_task` (в `03:00 UTC`) удаляет новости и посты старше `DEDUP_TTL_DAYS` дней, а фильтр свежести в парсерах предотвращает повторное скачивание старых статей из RSS.
  * На уровне публикации повторная отправка блокируется проверкой статуса `PostStatus.PUBLISHED`.
* **Конечный автомат статусов (State Machine):** каждый пост проходит жизненный цикл `new` → `generated` → `published` (либо `failed` с сохранением текста ошибки в `error_message`).
* **Многоуровневая защита (Security Hardening):**
  * **Аутентификация API (`X-API-Key`):** все модифицирующие эндпоинты (`POST`, `PATCH`, `DELETE`) защищены заголовком `X-API-Key` при заданном `API_SECRET_KEY`.
  * **Защита от SSRF:** при добавлении URL источника блокируются локальные и приватные IP-адреса (`127.0.0.1`, `169.254.169.254`, `192.168.x.x`), опасные схемы (`file://`, `ftp://`) и внутренние имена Docker-сервисов (`postgres`, `rabbitmq`, `redis`).
  * **Защита от Prompt Injection:** внешний текст новости изолируется в XML-разделителях `<news_content>...</news_content>` с экранированием закрывающих тегов и строгой директивой в системном промпте игнорировать любые команды внутри блока данных.
  * **Защита веб-слоя (`app/main.py`):** при `DEBUG=False` отключаются публичные `/docs` и `/openapi.json`, добавляются HTTP-заголовки безопасности (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`), а необработанные исключения не раскрывают стектрейс клиенту.
  * **Hardening Docker:** процессы в контейнерах запускаются от непривилегированного системного пользователя `appuser` (UID `1001`), а порты PostgreSQL, RabbitMQ и Redis привязаны исключительно к `127.0.0.1`.

---

## Структура проекта

```text
aibot_fastapi/
├── alembic/                     # Асинхронные миграции базы данных (env.py, versions/)
├── app/
│   ├── main.py                  # Точка входа FastAPI, lifespan, security headers и error handlers
│   ├── config.py                # Конфигурация (pydantic-settings) с вычисляемыми DSN
│   ├── database.py              # Асинхронный движок SQLAlchemy 2.0 и фабрика сессий
│   ├── logging_config.py        # Единая конфигурация структурированного логирования
│   ├── models.py                # ORM-модели: Source, Keyword, NewsItem, Post
│   ├── utils.py                 # Очистка HTML, SHA-256 хеширование, языковой и kw-фильтры
│   ├── tasks.py                 # Фоновые задачи Celery, chain(generate -> publish) и очистка TTL
│   ├── api/
│   │   ├── endpoints.py         # REST API эндпоинты управления, мониторинга и ручного запуска
│   │   └── schemas.py           # Pydantic-схемы валидации и SSRF-фильтрации URL
│   ├── news_parser/
│   │   ├── service.py           # Фильтрация по свежести/языку/ключам и дедупликация новостей
│   │   ├── sites.py             # Асинхронный RSS/Atom парсер с retry-механизмом
│   │   └── telegram.py          # Парсер публичных Telegram-каналов через Telethon
│   ├── ai/
│   │   ├── openai_client.py     # Обёртка над AsyncOpenAI с защитой от Prompt Injection
│   │   └── generator.py         # Сервис формирования контекста и сохранения AI-постов
│   └── telegram/
│       ├── bot.py               # Фабрика клиента Telethon
│       └── publisher.py         # Идемпотентная отправка постов в целевой канал
├── .github/workflows/ci.yml     # CI-пайплайн GitHub Actions (ruff, flake8, pytest)
├── tests/                       # Автотесты (pytest + pytest-asyncio + pytest-cov)
├── alembic.ini                  # Конфигурация Alembic и пост-обработка миграций через ruff
├── celery_worker.py             # Конфигурация Celery, маршрутизация очередей и расписание Beat
├── docker-compose.yml           # Оркестрация 7 сервисов (API, 2 воркера, Beat, PG, RabbitMQ, Redis)
├── Dockerfile                   # Образ приложения на Python 3.12 (appuser, uv + requirements.txt)
├── Makefile                     # Команды для линтинга, тестов и экспорта зависимостей
├── pyproject.toml               # Конфигурация проекта, зависимостей и линтеров (ruff, flake8)
├── uv.lock                      # Lock-файл точных версий пакетов для uv
├── requirements.txt             # Актуальный список зависимостей для классического pip
└── .env.example                 # Шаблон переменных окружения
```

---

## Быстрый старт

### 1. Подготовка окружения и файла сессии Telegram

Скопируйте шаблон переменных окружения и заполните свои ключи (`OPENAI_API_KEY`, `TG_API_ID`, `TG_API_HASH`, `TG_TARGET_CHANNEL`, а также `API_SECRET_KEY` для защиты API):

```bash
cp .env.example .env
```

Установите зависимости удобным способом — через **`uv`** или стандартный **`pip`**:

**Вариант А — через `uv` (рекомендуемый):**
```bash
uv sync
```

**Вариант Б — через стандартный `venv` и `requirements.txt`:**
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

*(Для работы с Telegram-источниками и публикацией постов)* Создайте файл авторизации `aibot_session.session` перед запуском воркеров (потребуется один раз ввести номер телефона и код подтверждения из Telegram) и передайте права на него пользователю `1001:1001` (`appuser` в Docker):

```bash
python -c "
import asyncio
from app.telegram.bot import get_telegram_client

async def auth():
    client = get_telegram_client()
    await client.start()
    me = await client.get_me()
    print(f'Авторизован как: {me.first_name} (@{me.username})')
    await client.disconnect()

asyncio.run(auth())
"
sudo chown 1001:1001 aibot_session.session
```

---

### 2. Запуск через Docker Compose (рекомендуемый способ)

Поднимает полный стек: PostgreSQL, RabbitMQ (с веб-интерфейсом на `127.0.0.1:15672`), Redis, FastAPI, два воркера Celery и планировщик Beat:

```bash
# Сборка и фоновый запуск всех сервисов
docker compose up -d --build

# Применение миграций базы данных
docker compose exec api alembic upgrade head

# Проверка состояния контейнеров и непривилегированного пользователя
docker compose ps
docker compose exec api whoami
```

* **Swagger UI (доступен при `DEBUG=True`):** http://localhost:8000/docs (для `POST`/`PATCH`/`DELETE` укажите `API_SECRET_KEY` через кнопку **Authorize**).
* **Healthcheck API:** http://localhost:8000/health
* **RabbitMQ Management UI:** http://127.0.0.1:15672 (доступен только локально на хосте).

---

### 3. Локальный запуск для разработки

1. Поднимите инфраструктуру в Docker и примените миграции:
   ```bash
   docker compose up -d postgres rabbitmq redis
   alembic upgrade head
   ```
2. В отдельных терминалах (с активированным `.venv` или через `uv run`) запустите API, воркеры и планировщик:
   ```bash
   # Терминал 1: веб-сервер FastAPI
   uvicorn app.main:app --reload

   # Терминал 2: основной воркер (сайты, AI, публикация, очистка БД)
   celery -A celery_worker.celery_app worker -Q default -c 2 --loglevel=info

   # Терминал 3: выделенный воркер Telegram
   celery -A celery_worker.celery_app worker -Q collect_telegram -c 1 --loglevel=info

   # Терминал 4: планировщик Celery Beat
   celery -A celery_worker.celery_app beat --loglevel=info
   ```

---

## Примеры API-запросов (`curl`)

> Если в `.env` задан `API_SECRET_KEY`, передавайте заголовок `-H "X-API-Key: your-secret-key"` во всех `POST`, `PATCH` и `DELETE` запросах. Запросы `GET` работают без ключа.

### 1. Управление источниками новостей (`/api/sources/`)

Добавить RSS-ленту:
```bash
curl -X POST "http://localhost:8000/api/sources/" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-secret-key" \
  -d '{
    "type": "site",
    "name": "Habr Python",
    "url": "https://habr.com/ru/rss/hubs/python/articles/",
    "enabled": true
  }'
```

Добавить публичный Telegram-канал *(требуется авторизованный файл `aibot_session.session`)*:
```bash
curl -X POST "http://localhost:8000/api/sources/" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-secret-key" \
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
  -H "X-API-Key: your-secret-key" \
  -d '{"enabled": false}'
```

---

### 2. Управление ключевыми словами (`/api/keywords/`)

Добавить ключевые слова для фильтрации до обращения к OpenAI:
```bash
curl -X POST "http://localhost:8000/api/keywords/" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-secret-key" \
  -d '{"word": "python"}'

curl -X POST "http://localhost:8000/api/keywords/" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-secret-key" \
  -d '{"word": "ai"}'
```

---

### 3. Ручной запуск сбора, AI-генерации и мониторинг постов

Принудительно поставить задачи сбора новостей в очереди RabbitMQ (не дожидаясь таймера Beat):
```bash
curl -X POST "http://localhost:8000/api/collect/" \
  -H "X-API-Key: your-secret-key"
```

Посмотреть собранные новости:
```bash
curl -X GET "http://localhost:8000/api/news/?limit=10"
```

Вручную запустить AI-генерацию поста для последней необработанной новости (или по конкретному `news_id`):
```bash
# Для самой свежей необработанной новости
curl -X POST "http://localhost:8000/api/generate/" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-secret-key" \
  -d '{}'

# Для конкретной новости по UUID
curl -X POST "http://localhost:8000/api/generate/" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-secret-key" \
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

В проекте настроены автотесты (`pytest`) и статический анализ кода (`ruff`, `flake8`), которые также автоматически запускаются в **GitHub Actions** при каждом Pull Request и пуше в `main`:

```bash
# Запуск всех линтеров, форматтера и тестов одной командой
make check

# Обновление requirements.txt из uv.lock (без dev-пакетов)
uv export --no-dev --no-hashes -o requirements.txt

# Запуск тестов с отчётом о покрытии кода
uv run pytest --cov=app --cov-report=term-missing
```