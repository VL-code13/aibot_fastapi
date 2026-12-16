# AI Telegram Post Generator (`aibot_fastapi`)

Автоматизированный асинхронный сервис для сбора новостей из веб-источников (RSS/Atom) и Telegram-каналов, двухуровневой дедупликации (SHA-256 + семантический TF-IDF), тематической фильтрации по пресетам (`TopicProfile`), AI-подбора новых уникальных источников, генерации постов с помощью LLM и публикации в Telegram через официальный **Telegram Bot API (`@BotFather`)**.

---

## Архитектура и ключевые инженерные решения

```text
┌───────────────────┐      HTTP / REST (X-API-Key)      ┌────────────────────────────┐
│  Клиент / Swagger │ ────────────────────────────────► │  FastAPI (app/main.py)     │
└───────────────────┘                                   │  • CRUD пресетов/источников│
                                                        │  • AI-поиск (/discover)    │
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
        │   PostgreSQL 16 (Async)     │                        │   Redis 7 (State & Backend) │
        │  • SQLAlchemy 2.0 + Alembic │                        │  • Состояния celery.chain   │
        │  • Тематические пресеты     │                        │  • Сессии AI-поиска (TTL 1ч)│
        │  • Блокировка FOR UPDATE    │                        └─────────────────────────────┘
        └─────────────────────────────┘
```

* **Работа через официального бота (`@BotFather`):** для публикации постов и интерактивного управления ботом (`/list_src`, `/add_src`, `/del_src`, `/list_kw`, `/add_kw`, `/del_kw`, `/collect`) регистрация приложения на `my.telegram.org` не требуется.
* **Тематические пресеты (`TopicProfile`) и маршрутизация:** позволяют разделять новостные потоки по рубрикам со своими ключевыми словами, списком стоп-слов (`exclude_keywords`), индивидуальным системным промптом (`custom_prompt`), хэштегом (`hashtag`) и целевым каналом (`target_channel`).
* **AI-поиск источников и RSS Auto-Discovery:** по текстовому описанию требований подбирает ровно $N$ уникальных рабочих источников, исключая уже добавленные и ранее просмотренные варианты (итеративные сессии в Redis), а по обычным ссылкам на сайты автоматически находит прямые URL RSS/Atom-лент.
* **Гибридный брокер задач (RabbitMQ + Redis):** RabbitMQ обеспечивает надёжную доставку задач с подтверждением после выполнения (`acks_late`), а Redis хранит промежуточные результаты цепочек `celery.chain` и состояние сессий AI-поиска.
* **Защита от флуд-лимитов и дублей:**
  * Ограничение скорости отправки в Telegram (`rate_limit="15/m"`) + обработка `HTTP 429 Too Many Requests` с ожиданием `Retry-After`.
  * Блокировка строки новости в PostgreSQL (`SELECT ... FOR UPDATE`) и проверка статуса в `generate_post_for_news` исключают повторные платные вызовы LLM при параллельных запросах.
  * Двухуровневый антидубль: точное совпадение SHA-256 от канонизированного URL/заголовка + семантическая фильтрация пересказов по косинусному сходству TF-IDF (`SEMANTIC_SIMILARITY_THRESHOLD`).
* **Защита от сетевых и LLM-угроз:**
  * Потоковое скачивание RSS-лент с ограничением размера ответа (`5 МБ`) и общим дедлайном против зависаний (Slowloris).
  * Защита от **SSRF** при добавлении источников (как через REST API и AI-поиск, так и через команду бота `/add_src`: блокировка `localhost`, внутренних имён Docker и приватных IP).
  * Защита от **Prompt Injection** и переполнения контекста при AI-генерации (обрезка до `12 000` символов, изоляция в тегах `<news_content>`).
  * Запуск Docker-контейнеров от непривилегированного пользователя `appuser` (`UID 1001`) и привязка портов БД, RabbitMQ и Redis исключительно к `127.0.0.1`.

---

## Технологический стек

* **Web API:** FastAPI, Pydantic v2, Uvicorn
* **База данных и миграции:** PostgreSQL 16, SQLAlchemy 2.0 (`asyncpg`), Alembic
* **Очередь задач и планировщик:** Celery 5, Celery Beat, RabbitMQ 3, Redis 7
* **AI-генерация и поиск источников:** OpenAI-совместимый API (`AsyncOpenAI`, Structured JSON Output)
* **Интеграция с Telegram:** Telegram Bot API (`httpx`, Long Polling), опционально Telethon (MTProto)
* **Парсинг и фильтрация:** `httpx`, `feedparser`, `beautifulsoup4`, `langdetect`, `scikit-learn` / TF-IDF
* **Управление зависимостями и качество кода:** `uv`, `requirements.txt`, `pytest` (47 тестов), `ruff`, `flake8`

---

## Структура проекта

```text
aibot_fastapi/
├── .github/workflows/ci.yml     # CI/CD пайплайн GitHub Actions (ruff, flake8, pytest)
├── alembic/                     # Асинхронные миграции базы данных (Alembic)
├── app/
│   ├── ai/
│   │   ├── discovery_session.py # Хранилище итеративных сессий AI-поиска в Redis
│   │   ├── generator.py         # Генератор постов с учётом custom_prompt и hashtag пресета
│   │   ├── openai_client.py     # Асинхронный клиент LLM API с защитой от Prompt Injection
│   │   └── source_discoverer.py # AI-подбор и верификация N уникальных источников
│   ├── api/
│   │   ├── endpoints.py         # REST API эндпоинты (пресеты, источники, AI-поиск, посты)
│   │   └── schemas.py           # Pydantic-схемы валидации и фильтр от SSRF
│   ├── news_parser/
│   │   ├── rss_discovery.py     # Автообнаружение RSS/Atom-лент (BeautifulSoup + эвристики)
│   │   ├── service.py           # Фильтрация (свежесть, язык, стоп-слова, ключи) и TF-IDF
│   │   ├── sites.py             # Потоковый RSS/Atom парсер с лимитом 5 МБ и retry
│   │   └── telegram.py          # Опциональный парсер публичных TG-каналов (Telethon)
│   ├── telegram/
│   │   ├── bot.py               # Фабрика клиента Telethon (для опционального MTProto)
│   │   ├── bot_listener.py      # Интерактивный Telegram-бот (/add_src, /add_kw, /collect)
│   │   └── publisher.py         # Публикация постов (с маршрутизацией по target_channel)
│   ├── config.py                # Конфигурация приложения (pydantic-settings)
│   ├── database.py              # Асинхронный движок и сессии SQLAlchemy
│   ├── logging_config.py        # Единая настройка логирования
│   ├── main.py                  # Точка входа FastAPI, Security Headers, /health
│   ├── models.py                # ORM-модели: TopicProfile, Source, Keyword, NewsItem, Post
│   ├── tasks.py                 # Фоновые задачи Celery, цепочки и очистка БД по TTL
│   └── utils.py                 # Очистка HTML, канонизация URL, SHA-256, обрезка 4096 симв.
├── tests/                       # Модульные и интеграционные тесты (47 тестов pytest)
├── celery_worker.py             # Настройка Celery Worker, очередей RabbitMQ и Beat
├── docker-compose.yml           # Оркестрация API, БД, RabbitMQ, Redis, Worker, Beat и Bot
├── Dockerfile                   # Образ приложения на Python 3.12 (пользователь appuser, uv)
├── Makefile                     # Команды разработки, тестирования, линтинга и экспорта
├── pyproject.toml               # Конфигурация проекта и зависимостей (uv / ruff)
├── uv.lock                      # Lock-файл точных версий пакетов для uv
└── requirements.txt             # Актуальный список зависимостей для стандартного pip
```

---

## Тематические пресеты (`TopicProfile`) и маршрутизация источников

Для разделения новостных потоков по независимым рубрикам в проекте реализованы **тематические профили (`TopicProfile`)**:
* **Свои ключевые слова и стоп-слова (`exclude_keywords`):** каждый профиль связывается с набором разрешённых ключевых слов из общего словаря и списком стоп-слов (например, `вакансия`, `вебинар`), которые отсекают информационный шум ещё до дедупликации и обращения к нейросети.
* **Индивидуальные правила публикации:** для профиля можно задать собственный стиль генерации (`custom_prompt`), хэштег рубрики (`hashtag`) и целевой Telegram-канал (`target_channel`).
* **Группировка источников:** при создании источника (`POST /api/sources/`) можно указать `profile_id` — один и тот же RSS-портал или канал можно привязать к нескольким разным профилям (`uq_source_profile_url`), а парсеры будут отбирать из него новости строго по правилам соответствующего профиля.
* **REST API управления пресетами:** `GET /api/presets/`, `POST /api/presets/`, `PATCH /api/presets/{profile_id}`, `DELETE /api/presets/{profile_id}`, а также фильтрация `GET /api/sources/?profile_id=...` и `GET /api/news/?profile_id=...`.

---

## AI-поиск уникальных источников и RSS Auto-Discovery

Для быстрого наполнения базы качественными каналами и СМИ по текстовому описанию требований реализован модуль `app/ai/source_discoverer.py` и автоматическое обнаружение лент `app/news_parser/rss_discovery.py`:
* **Подбор ровно $N$ новых источников (`POST /api/sources/discover`):** нейросеть подбирает кандидатов по описанию (например, *«Крупный ИТ новостной портал»*), исключая все уже добавленные в базу (в рамках выбранного `profile_id`) и ранее показанные в текущей сессии адреса.
* **Автообнаружение и проверка работоспособности:** каждый предложенный веб-сайт автоматически проверяется через `discover_rss_feed_url` (поиск `<link rel="alternate" type="application/rss+xml">` через `BeautifulSoup` и проверка стандартных путей `/rss`, `/feed`, `/rss.xml`, `/atom.xml`) с валидацией XML-ленты, а Telegram-каналы проверяются на публичную доступность.
* **Итеративный выбор и запуск сбора (`POST /api/sources/discover/{session_id}/commit`):** сессия хранится в Redis (`aibot:discover:{session_id}`, TTL 1 час), позволяя сохранить отмеченные кандидаты в выбранный тематический профиль (`collect_now=true` сразу запускает парсинг) или запросить следующую порцию из $N$ уникальных источников (`more=true`).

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

Откройте файл `.env` и заполните обязательные параметры (значения записываются в одну строку, без лишних пробелов в конце):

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
2. **Альтернатива — добавление источника или AI-подбор через REST API (`http://localhost:8000/docs`):**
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
3. Через несколько секунд парсер соберёт подходящие новости, нейросеть сгенерирует пост, а бот опубликует его в ваш канал (`TG_TARGET_CHANNEL`).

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
# 1. Создание тематического пресета с ключевыми словами и стоп-словами
curl -X POST "http://localhost:8000/api/presets/" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ваш_ключ" \
  -d '{
    "name": "ИТ и AI",
    "keyword_ids": [1],
    "exclude_keywords": ["вакансия", "вебинар"],
    "hashtag": "#AI"
  }'

# 2. AI-подбор 3 уникальных ИТ-источников под заданный профиль
curl -X POST "http://localhost:8000/api/sources/discover" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ваш_ключ" \
  -d '{
    "query": "Крупный ИТ новостной портал с техническими обзорами",
    "type": "site",
    "limit": 3,
    "profile_id": 1
  }'

# 3. Сохранение выбранных кандидатов (индексы 0 и 2) и запуск немедленного сбора
curl -X POST "http://localhost:8000/api/sources/discover/<session_id>/commit" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ваш_ключ" \
  -d '{"selected_indices": [0, 2], "collect_now": true}'

# 4. Просмотр собранных новостей и истории опубликованных постов
curl -X GET "http://localhost:8000/api/news/?limit=10&offset=0"
curl -X GET "http://localhost:8000/api/posts/?status=published&limit=20&offset=0"
curl -X GET "http://localhost:8000/api/posts/errors"
```

---

## Тестирование, актуализация зависимостей и контроль качества

```bash
# Запуск линтеров (ruff, flake8) и всех 47 автотестов (pytest)
make check

# Отчёт о покрытии кода тестами
make cov

# Актуализация uv.lock и экспорт чистых runtime-зависимостей в requirements.txt
uv lock
uv export --no-dev --no-hashes -o requirements.txt
```