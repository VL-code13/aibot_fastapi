# AI News Publisher (`aibot_fastapi`)

Асинхронный микросервисный конвейер на базе **FastAPI**, **PostgreSQL**, **RabbitMQ**, **Redis**, **Celery** и **OpenAI API** для автоматического сбора новостей из RSS/Atom-лент и публичных Telegram-каналов, интеллектуальной фильтрации, AI-оценки важности (1–10), тематического рерайта, формирования дайджестов и публикации постов с опциональной премодерацией в Telegram-боте.

---

## Ключевые возможности

1. **Мульти-источниковый сбор и RSS Auto-Discovery:**
   * Парсинг RSS/Atom-лент (`httpx` + `feedparser`) и публичных Telegram-каналов (`Telethon`).
   * **Автоматический поиск RSS-ленты (`RSS Auto-Discovery`):** при указании обычного URL главной страницы сайта сервис находит `<link rel="alternate" type="application/rss+xml">` или проверяет стандартные пути (`/feed`, `/rss`, `/atom.xml`).
   * **AI-поисковик источников (`POST /api/sources/discover` и `/discover` в боте):** подбирает реальные уникальные источники по текстовому запросу с проверкой доступности, итеративной догрузкой и исключением дублей из БД и текущей сессии.
   * **SSRF-защита:** блокировка локальных и приватных адресов (`127.0.0.1`, `localhost`, `169.254.169.254`, внутренних сетей Docker).
2. **Многоуровневая фильтрация и антидубли:**
   * Дедупликация по SHA-256 хешу очищенного URL (без `utm_*` и трекинг-меток).
   * Семантический антидубль на базе **TF-IDF + косинусного сходства** (отсеивает пересказы одной и той же новости из разных СМИ за окно `SEMANTIC_DEDUP_HOURS`).
   * Фильтрация по языкам (`ALLOWED_LANGUAGES`), ключевым словам (`Keyword`) и стоп-словам (`StopWord`).
3. **Тематические рубрики (пресеты), AI-оценка важности (1–10) и дайджесты:**
   * Разделение потоков по рубрикам (`TopicProfile`): у каждого профиля свой набор источников, индивидуальный стиль промпта (`custom_prompt`), хэштег (`hashtag`) и целевой Telegram-канал (`target_channel`).
   * **AI-скоринг (`NewsImportanceScorer`):** оценка каждой новости по шкале `1..10`. Новости ниже порога `MIN_IMPORTANCE_SCORE` не публикуются отдельными постами, а накапливаются в БД для вечернего дайджеста.
   * **Автоматические и ручные дайджесты (`DigestGenerator`):** ежедневная сборка сводки главных новостей в Celery Beat (`DIGEST_HOUR_UTC`) и ручной запуск через `POST /api/digests/generate`.
4. **Премодерация и управление через Telegram-бота (`bot-listener`):**
   * При `MODERATION_REQUIRED=True` сгенерированные посты отправляются администраторам (`TG_ADMIN_IDS`) в личный чат с ботом с inline-кнопками **«✅ Опубликовать»** и **«🗑 Отклонить»**.
   * Полное управление источниками, ключевыми словами, тематическими рубриками, AI-поиском и внеочередным сбором новостей прямо из интерфейса Telegram.

---

## Стек технологий

* **Backend / API:** Python 3.12, FastAPI, Pydantic v2, Uvicorn
* **База данных и миграции:** PostgreSQL 16, SQLAlchemy 2.0 (asyncpg), Alembic
* **Брокер и фоновые задачи:** RabbitMQ, Redis, Celery, Celery Beat
* **AI и NLP:** OpenAI API (`AsyncOpenAI`), `scikit-learn` (TF-IDF), `langdetect`, `BeautifulSoup4`, `feedparser`
* **Telegram:** Telegram Bot API (`httpx` Long Polling + inline-кнопки), `Telethon` (опционально для чтения каналов)
* **Инфраструктура и качество кода:** Docker, Docker Compose, `uv`, `ruff`, `flake8`, `pytest` (49 тестов), GitHub Actions CI

---

## Структура проекта

```text
aibot_fastapi/
├── alembic/                     # Миграции базы данных (Alembic)
├── app/
│   ├── ai/
│   │   ├── digest.py            # Сборка вечерних и тематических дайджестов
│   │   ├── generator.py         # Сервисный слой AI-генерации постов по профилям
│   │   ├── openai_client.py     # Клиент OpenAI с защитой от Prompt Injection
│   │   ├── scorer.py            # AI-оценка важности новостей (1–10)
│   │   └── source_discoverer.py # AI-поисковик источников + RSS Auto-Discovery
│   ├── api/
│   │   ├── endpoints.py         # REST API (X-API-Key, пресеты, discover, дайджесты)
│   │   └── schemas.py           # Pydantic-схемы и SSRF-фильтр URL
│   ├── news_parser/
│   │   ├── service.py           # Создание новостей, языковой/стоп-лист/TF-IDF фильтры
│   │   ├── sites.py             # Асинхронный парсер RSS/Atom лент
│   │   └── telegram.py          # Парсер публичных Telegram-каналов (Telethon)
│   ├── telegram/
│   │   ├── bot.py               # Фабрика клиента Telethon
│   │   ├── bot_listener.py      # Long Polling бота: команды, клавиатура и премодерация
│   │   └── publisher.py         # Публикация в канал и отправка карточек на модерацию
│   ├── config.py                # Настройки приложения и промпты (pydantic-settings)
│   ├── database.py              # Асинхронный движок и сессии SQLAlchemy
│   ├── logging_config.py        # Централизованная настройка логирования
│   ├── main.py                  # Точка входа FastAPI, Security Headers и /health
│   ├── models.py                # ORM-модели: TopicProfile, Source, Keyword, StopWord, NewsItem, Post
│   ├── tasks.py                 # Фоновые задачи Celery, премодерация и очистка БД по TTL
│   └── utils.py                 # Очистка HTML, SHA-256 хеш, TF-IDF сходство
├── tests/                       # Модульные и интеграционные тесты (49 тестов pytest)
├── celery_worker.py             # Конфигурация Celery Worker, очередей RabbitMQ и Celery Beat
├── docker-compose.yml           # Оркестрация API, PostgreSQL, RabbitMQ, Redis, Worker, Beat и Bot
├── Dockerfile                   # Образ приложения на Python 3.12 (пользователь appuser)
├── Makefile                     # Команды разработки, тестирования, линтинга и экспорта зависимостей
├── pyproject.toml               # Конфигурация проекта и зависимостей (uv / ruff)
├── uv.lock                      # Lock-файл точных версий пакетов для uv
└── requirements.txt             # Актуальный список зависимостей для классического pip
```

---

## Быстрый старт

### 1. Подготовка переменных окружения
```bash
cp .env.example .env
```
Заполните в `.env` ключевые параметры:
* `OPENAI_API_KEY` и `OPENAI_MODEL` (например, `gpt-4o-mini`)
* `TG_BOT_TOKEN` (токен бота от `@BotFather`)
* `TG_TARGET_CHANNEL` (например, `@my_news_channel`)
* `TG_ADMIN_IDS` (ваш числовой Telegram ID из `@userinfobot`)
* `MODERATION_REQUIRED=True` (если хотите одобрять посты кнопками в боте перед публикацией)

### 2. Запуск всего стека через Docker Compose
```bash
make up
docker compose exec api alembic upgrade head
```
Команда запустит все сервисы: `api` (`:8000`), `db` (PostgreSQL), `rabbitmq` (`:15672`), `redis`, `worker`, `worker-telegram`, `beat` и `bot-listener`.

* Интерактивная документация **Swagger UI** (при `LOG_LEVEL=DEBUG`): `http://localhost:8000/docs`
* Панель управления **RabbitMQ**: `http://localhost:15672`

### 3. Локальный запуск для разработки
```bash
uv sync --dev
make db-up
uv run alembic upgrade head
make run
```

---

## Основные команды Telegram-бота (для `TG_ADMIN_IDS`)

* `/start`, `/help` — справка и закрепление постоянной клавиатуры управления
* `/list_src`, `/add_src <url> [название]`, `/del_src <id>` — управление источниками новостей
* `/discover <запрос>` — AI-подбор 5 новых проверенных RSS-источников по теме
* `/list_presets`, `/add_preset <название> | <#хэштег> | <@канал>`, `/del_preset <id>` — управление тематическими рубриками
* `/list_kw`, `/add_kw <слово>`, `/del_kw <слово>` — управление ключевыми словами
* `/collect` — внеочередной запуск сбора новостей
* **Inline-кнопки на карточке поста (при `MODERATION_REQUIRED=True`):** `✅ Опубликовать` / `🗑 Отклонить`

---

## Примеры основных API-запросов

*(Если в `.env` задан `API_SECRET_KEY`, добавляйте заголовок `-H "X-API-Key: ваш_ключ"` ко всем `POST` / `PATCH` / `DELETE` запросам.)*

```bash
# 1. AI-поиск новых уникальных источников с предпросмотром (итеративная сессия в Redis)
curl -X POST "http://localhost:8000/api/sources/discover" \
  -H "Content-Type: application/json" \
  -d '{"query": "новости Python и FastAPI", "type": "site", "count": 5}'

# 2. Сохранение выбранных источников из сессии поиска в БД
curl -X POST "http://localhost:8000/api/sources/discover/<session_id>/commit" \
  -H "Content-Type: application/json" \
  -d '{"selected_urls": ["https://habr.com/ru/rss/hubs/python/articles/"]}'

# 3. Ручная генерация (и опциональная публикация) новостного дайджеста
curl -X POST "http://localhost:8000/api/digests/generate" \
  -H "Content-Type: application/json" \
  -d '{"hours": 24, "min_score": 5, "limit": 10, "publish": false}'

# 4. Просмотр новостей, опубликованных постов и журнала ошибок
curl -X GET "http://localhost:8000/api/news/?limit=10&offset=0"
curl -X GET "http://localhost:8000/api/posts/?status=published&limit=20&offset=0"
curl -X GET "http://localhost:8000/api/posts/errors"
```

---

## Тестирование и контроль качества

```bash
# Полная проверка: автоформатирование (ruff), линтинг (flake8) и все 49 автотестов (pytest)
make check

# Отчёт о покрытии кода тестами
make cov

```
