# AI Telegram Post Generator (`aibot_fastapi`)

Автоматизированный асинхронный сервис для сбора новостей из веб-источников (RSS/Atom) и Telegram-каналов, двухуровневой дедупликации (SHA-256 + семантический TF-IDF), фильтрации по языку и ключевым словам, генерации постов с помощью OpenAI API и публикации в Telegram-канал через официальный **Telegram Bot API (`@BotFather`)**.

---

## Архитектура и ключевые инженерные решения

```text
┌───────────────────┐      HTTP / REST (X-API-Key)      ┌────────────────────────────┐
│  Клиент / Swagger │ ────────────────────────────────► │  FastAPI (app/main.py)     │
└───────────────────┘                                   │  • CRUD источников и слов  │
                                                        │  • Пагинация limit/offset  │
┌───────────────────┐      Long Polling (Bot API)       │  • /api/collect/, /generate │
│  Telegram Admin   │ ◄───────────────────────────────► └─────────────┬──────────────┘
│ (/add_src,/add_kw)│   bot-listener (bot_listener.py)                │
└───────────────────┘                                                 ▼
                                                        ┌────────────────────────────┐
┌───────────────────┐      Расписание (Celery Beat)     │   RabbitMQ (Broker)        │
│   Celery Beat     │ ────────────────────────────────► │  • default (сайты, AI, TG) │
│  • Сбор (30 мин)  │                                   │  • collect_telegram (c=1)  │
│  • Очистка (03:00)│                                   └──────┬──────────────┬──────┘
└───────────────────┘                                          │              │
                       ┌───────────────────────────────────────┘              │
                       ▼                                                      ▼
        ┌─────────────────────────────┐                        ┌─────────────────────────────┐
        │   Celery Worker (default)   │                        │ Celery Worker (tg, c=1)     │
        │  • Потоковый RSS парсер     │                        │  • Опциональный Telethon    │
        │  • OpenAI генерация (chain) │                        │  • Изоляция сессии (.session)│
        │  • Публикация (15/m + 429)  │                        └──────────────┬──────────────┘
        └──────────────┬──────────────┘                                       │
                       │                                                      │
                       ▼                                                      ▼
        ┌─────────────────────────────┐                        ┌─────────────────────────────┐
        │   PostgreSQL 16 (Async)     │                        │   Redis 7 (Result Backend)  │
        │  • SQLAlchemy 2.0 + Alembic │                        │  • Состояния celery.chain   │
        │  • Блокировка FOR UPDATE    │                        └─────────────────────────────┘
        └─────────────────────────────┘
```

* **Работа через официального бота (`@BotFather`):** для публикации постов и интерактивного управления ботом (`/list_src`, `/add_src`, `/del_src`, `/list_kw`, `/add_kw`, `/del_kw`, `/collect`) регистрация приложения на `my.telegram.org` не требуется.
* **Гибридный брокер задач (RabbitMQ + Redis):** RabbitMQ обеспечивает надёжную доставку задач с подтверждением после выполнения (`acks_late`), а Redis хранит промежуточные результаты цепочек `celery.chain`.
* **Защита от флуд-лимитов и дублей:**
  * Ограничение скорости отправки в Telegram (`rate_limit="15/m"`) + обработка `HTTP 429 Too Many Requests` с ожиданием `Retry-After`.
  * Блокировка строки новости в PostgreSQL (`SELECT ... FOR UPDATE`) и проверка статуса в `generate_post_for_news` исключают повторные платные вызовы OpenAI при параллельных запросах.
  * Двухуровневый антидубль: точное совпадение SHA-256 от канонизированного URL/заголовка + семантическая фильтрация пересказов по косинусному сходству TF-IDF (`SEMANTIC_SIMILARITY_THRESHOLD`).
* **Защита от сетевых и LLM-угроз:**
  * Потоковое скачивание RSS-лент с ограничением размера ответа (`5 МБ`) и общим дедлайном против зависаний (Slowloris).
  * Защита от **SSRF** при добавлении источников (как через REST API, так и через команду бота `/add_src`: блокировка `localhost`, внутренних имён Docker и приватных IP).
  * Защита от **Prompt Injection** и переполнения контекста при AI-генерации (обрезка до `12 000` символов, изоляция в тегах `<news_content>`).
  * Запуск Docker-контейнеров от непривилегированного пользователя `appuser` (`UID 1001`) и привязка портов БД, RabbitMQ и Redis исключительно к `127.0.0.1`.

---

## Технологический стек

* **Web API:** FastAPI, Pydantic v2, Uvicorn
* **База данных и миграции:** PostgreSQL 16, SQLAlchemy 2.0 (`asyncpg`), Alembic
* **Очередь задач и планировщик:** Celery 5, Celery Beat, RabbitMQ 3, Redis 7
* **AI-генерация:** OpenAI API (`AsyncOpenAI`, поддержка классических и reasoning-моделей)
* **Интеграция с Telegram:** Telegram Bot API (`httpx`, Long Polling), опционально Telethon (MTProto)
* **Парсинг и фильтрация:** `httpx`, `feedparser`, `langdetect`, `scikit-learn` / TF-IDF
* **Управление зависимостями и качество кода:** `uv`, `requirements.txt`, `pytest` (42 теста), `ruff`, `flake8`

---

## Структура проекта

```text
aibot_fastapi/
├── .github/workflows/ci.yml     # CI/CD пайплайн GitHub Actions (ruff, flake8, pytest)
├── alembic/                     # Асинхронные миграции базы данных (Alembic)
├── app/
│   ├── ai/
│   │   ├── generator.py         # Генератор постов с блокировкой FOR UPDATE от гонок
│   │   └── openai_client.py     # Клиент OpenAI API с защитой от Prompt Injection
│   ├── api/
│   │   ├── endpoints.py         # REST API эндпоинты (X-API-Key, пагинация limit/offset)
│   │   └── schemas.py           # Pydantic-схемы валидации и фильтр от SSRF
│   ├── news_parser/
│   │   ├── service.py           # Фильтрация (свежесть, язык, слова) и TF-IDF антидубль
│   │   ├── sites.py             # Потоковый RSS/Atom парсер с лимитом 5 МБ и retry
│   │   └── telegram.py          # Опциональный парсер публичных TG-каналов (Telethon)
│   ├── telegram/
│   │   ├── bot.py               # Фабрика клиента Telethon (для опционального MTProto)
│   │   ├── bot_listener.py      # Интерактивный Telegram-бот (/add_src, /add_kw, /collect)
│   │   └── publisher.py         # Публикация постов (Bot API / Dry Run / Telethon)
│   ├── config.py                # Конфигурация приложения (pydantic-settings)
│   ├── database.py              # Асинхронный движок и сессии SQLAlchemy
│   ├── logging_config.py        # Единая настройка логирования
│   ├── main.py                  # Точка входа FastAPI, Security Headers, /health
│   ├── models.py                # ORM-модели: Source, Keyword, NewsItem, Post
│   ├── tasks.py                 # Фоновые задачи Celery, цепочки и очистка БД по TTL
│   └── utils.py                 # Очистка HTML, канонизация URL, SHA-256, обрезка 4096 симв.
├── tests/                       # Модульные и интеграционные тесты (42 теста pytest)
├── celery_worker.py             # Настройка Celery Worker, очередей RabbitMQ и Beat
├── docker-compose.yml           # Оркестрация API, БД, RabbitMQ, Redis, Worker, Beat и Bot
├── Dockerfile                   # Образ Python 3.12 (пользователь appuser, uv + requirements.txt)
├── Makefile                     # Команды разработки, тестирования, линтинга и экспорта
├── pyproject.toml               # Конфигурация проекта и зависимостей (uv / ruff)
├── uv.lock                      # Lock-файл точных версий пакетов для uv
└── requirements.txt             # Актуальный список зависимостей для стандартного pip
```

---

## Пошаговый запуск проекта (рекомендуемый способ)

Наиболее правильный и надёжный способ развёртывания — через **Docker Compose** с подключением официального бота Telegram (`@BotFather`). Регистрация приложения на `my.telegram.org` **не требуется**.

### Шаг 1. Создание и настройка Telegram-бота через `@BotFather`

1. Откройте в Telegram официального бота [**@BotFather**](https://t.me/BotFather) и отправьте команду `/newbot`.
2. Укажите отображаемое имя бота (например, `AI News Publisher`) и уникальный username, оканчивающийся на `bot` (например, `my_aibot_news_bot`).
3. Скопируйте выданный HTTP API-токен вида `7123456789:AAH...` — это ваш `TG_BOT_TOKEN`.
4. Настройте базовую безопасность бота в `@BotFather`:
   * `/setjoingroups` → выберите бота → `Disable` (запрет добавления в посторонние группы);
   * `/setprivacy` → выберите бота → `Enable`.
5. **Подключите бота к целевому каналу:**
   * Создайте или откройте ваш Telegram-канал (`MyNewsDigest`).
   * Зайдите в **Управление каналом → Администраторы → Добавить администратора**, найдите своего бота по `@username` и выдайте ему **только одно право — «Публикация сообщений»** (*Post Messages*).
   * Определите значение `TG_TARGET_CHANNEL`:
     * если канал **публичный** — укажите его `@username` (например, `@my_news_digest`);
     * если канал **приватный (частный)** — откройте канал в Telegram Web (`web.telegram.org/k/#-5821171128`) и добавьте префикс `-100` перед цифрами после `#-` (например, `-1005821172118`).
6. **Узнайте свой Telegram User ID для управления ботом:**
   * Напишите любое сообщение боту [**@userinfobot**](https://t.me/userinfobot) и скопируйте ваш числовой `Id` (например, `123456789`) для переменной `TG_ADMIN_IDS`. Только пользователи из этого списка смогут управлять источниками, ключевыми словами и запуском сбора новостей из чата с ботом.

---

### Шаг 2. Клонирование репозитория и настройка `.env`

```bash
git clone https://github.com/VL-code13/aibot_fastapi.git
cd aibot_fastapi
cp .env.example .env
```

Откройте файл `.env` и заполните обязательные параметры (без кавычек и лишних пробелов в конце строк):

```env
DEBUG=True

# Надёжные пароли для локальных контейнеров БД и брокера
POSTGRES_USER=aibot
POSTGRES_PASSWORD=aibot_strong_pass
POSTGRES_DB=aibot
RABBITMQ_USER=aibot
RABBITMQ_PASSWORD=aibot_strong_pass

# Ключ и модель OpenAI API
OPENAI_API_KEY=sk-proj-ваш_ключ_openai
OPENAI_MODEL=gpt-4o-mini

# Настройки Telegram-бота (@BotFather)
TG_BOT_TOKEN=7123456789:AAH_ваш_токен_от_BotFather
TG_TARGET_CHANNEL=-1005821172118
TG_ADMIN_IDS=123456789
TELEGRAM_DRY_RUN=False

# Секретный ключ для защиты изменяющих запросов REST API (POST/PATCH/DELETE)
API_SECRET_KEY=придумайте_секретный_ключ
```

*(Поля `TG_API_ID` и `TG_API_HASH` оставьте со значениями по умолчанию — при заполненном `TG_BOT_TOKEN` они не используются).*

---

### Шаг 3. Сборка и запуск всех сервисов в Docker Compose

1. **Соберите образы и запустите все 8 контейнеров в фоновом режиме:**
   ```bash
   docker compose up -d --build
   ```
2. **Примените миграции базы данных PostgreSQL:**
   ```bash
   docker compose exec api alembic upgrade head
   ```
3. **Проверьте здоровье всех сервисов:**
   ```bash
   docker compose ps
   curl -i http://localhost:8000/health
   ```
   Убедитесь, что `postgres`, `rabbitmq` и `redis` находятся в статусе `healthy`, а `api`, `worker`, `worker-telegram`, `beat` и `bot-listener` — в статусе `Up`.

---

### Шаг 4. Первичная настройка источников и проверка работы

1. **Настройте источники и ключевые слова прямо через вашего Telegram-бота (рекомендуется):**
   * Откройте чат с вашим ботом в Telegram и нажмите кнопку **«Меню» (Menu)** слева от поля ввода.
   * Добавьте RSS-ленту: `/add_src https://habr.com/ru/rss/hubs/python/articles/ Habr Python` (проверить список: `/list_src`, удалить по ID: `/del_src 1`).
   * Добавьте ключевое слово: `/add_kw python` (проверить список: `/list_kw`, удалить: `/del_kw python`).
   * Запустите внеочередной сбор новостей: `/collect` — бот поставит фоновую задачу в RabbitMQ.
2. **Альтернатива — добавление источника через REST API (или Swagger UI `http://localhost:8000/docs`):**
   ```bash
   curl -X POST "http://localhost:8000/api/sources/" \
     -H "Content-Type: application/json" \
     -H "X-API-Key: придумайте_секретный_ключ" \
     -d '{
       "type": "site",
       "name": "Habr Python",
       "url": "https://habr.com/ru/rss/hubs/python/articles/",
       "enabled": true
     }'
   ```
3. Через несколько секунд парсер соберёт подходящие новости, OpenAI сгенерирует пост, а бот опубликует его в ваш канал (`TG_TARGET_CHANNEL`).

---

## Локальный запуск для разработки (без упаковки кода в Docker)

Если вы разрабатываете новые функции и хотите запускать Python-процессы напрямую на хосте:

**Установка зависимостей через `uv` (рекомендуется):**
```bash
uv sync --dev
```

**Или через стандартный `venv` и `requirements.txt`:**
```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

**Запуск инфраструктуры и сервисов:**
```bash
# 1. Поднимаем только PostgreSQL, RabbitMQ и Redis в Docker
docker compose up -d postgres rabbitmq redis

# 2. Применяем миграции БД и запускаем веб-сервер FastAPI
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# 3. В отдельных терминалах запускаем воркеры, планировщик и слушатель бота
uv run celery -A celery_worker.celery_app worker -Q default -c 2 --loglevel=info
uv run celery -A celery_worker.celery_app beat --loglevel=info
uv run python -m app.telegram.bot_listener
```

---

## Примеры основных API-запросов

*(Если в `.env` задан `API_SECRET_KEY`, добавляйте заголовок `-H "X-API-Key: ваш_ключ"` ко всем `POST`/`PATCH`/`DELETE` запросам.)*

```bash
# Просмотр собранных новостей с постраничной навигацией (limit и offset)
curl -X GET "http://localhost:8000/api/news/?limit=10&offset=0"

# Просмотр истории опубликованных постов
curl -X GET "http://localhost:8000/api/posts/?status=published&limit=20&offset=0"

# Журнал ошибок генерации и публикации
curl -X GET "http://localhost:8000/api/posts/errors"

# Ручной запуск сбора новостей и генерации поста
curl -X POST "http://localhost:8000/api/collect/" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ваш_ключ" \
  -d '{"target": "site"}'

curl -X POST "http://localhost:8000/api/generate/" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ваш_ключ" \
  -d '{}'
```

---

## Тестирование, актуализация зависимостей и контроль качества

```bash
# Запуск линтеров (ruff, flake8) и всех 42 автотестов (pytest)
make check

# Отчёт о покрытии кода тестами
make cov

# Актуализация uv.lock и экспорт чистых runtime-зависимостей в requirements.txt
uv lock
uv export --no-dev --no-hashes -o requirements.txt
```
### Тематические пресеты (`TopicProfile`) и маршрутизация источников

Для разделения новостных потоков по независимым рубрикам в проекте реализованы **тематические профили (`TopicProfile`)**:
- **Свои ключевые слова и стоп-слова (`exclude_keywords`):** каждый профиль связывается с набором разрешённых ключевых слов из общего словаря и списком стоп-слов (например, `вакансия`, `вебинар`), которые отсекают информационный шум ещё до дедупликации и обращения к нейросети.
- **Индивидуальные правила публикации:** для профиля можно задать собственный стиль генерации (`custom_prompt`), хэштег рубрики (`hashtag`) и целевой Telegram-канал (`target_channel`).
- **Группировка источников:** при создании источника (`POST /api/sources/`) можно указать `profile_id` — один и тот же RSS-портал или канал можно привязать к нескольким разным профилям (`uq_source_profile_url`), а парсеры будут отбирать из него новости строго по правилам соответствующего профиля.
- **REST API управления пресетами:** `GET /api/presets/`, `POST /api/presets/`, `PATCH /api/presets/{profile_id}`, `DELETE /api/presets/{profile_id}`, а также фильтрация `GET /api/sources/?profile_id=...` и `GET /api/news/?profile_id=...`.
