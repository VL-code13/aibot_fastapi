"""Конфигурация приложения на базе pydantic-settings с вычисляемыми DSN."""

import json
import sys
from typing import Annotated
from urllib.parse import quote

from pydantic import Field, computed_field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Основные настройки подключения к БД, RabbitMQ, Redis, OpenAI и Telegram."""

    # --- База данных PostgreSQL ---
    POSTGRES_USER: str = "aibot"
    POSTGRES_PASSWORD: str = "aibot"
    POSTGRES_DB: str = "aibot"
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    # Позволяет переопределить строку подключения целиком (например, для SQLite в pytest).
    CUSTOM_DATABASE_URL: str | None = None

    # --- Брокер задач RabbitMQ ---
    RABBITMQ_USER: str = "aibot"
    RABBITMQ_PASSWORD: str = "aibot"
    RABBITMQ_HOST: str = "localhost"
    RABBITMQ_PORT: int = 5672
    RABBITMQ_VHOST: str = "aibot"

    # --- Хранилище результатов Redis ---
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0

    # --- Интеграция с OpenAI API ---
    OPENAI_API_KEY: str = "sk-placeholder"
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_TEMPERATURE: float = Field(default=0.7, ge=0.0, le=2.0)
    OPENAI_MAX_TOKENS: int = Field(default=600, ge=50, le=4096)
    AI_SYSTEM_PROMPT: str = (
        "Ты — опытный редактор технологического Telegram-канала. "
        "Сделай краткое, интересное описание новости для Telegram-канала, "
        "добавь уместные emoji и вовлекающий призыв к действию (call to action) в конце. "
        "Пиши живым, лаконичным языком без воды, структурируй текст абзацами."
    )

    # --- Интеграция с Telegram (клиентская библиотека Telethon и резервный Bot API) ---
    TG_API_ID: int = 123456
    TG_API_HASH: str = "placeholder_hash"
    TG_SESSION_NAME: str = "aibot_session"
    TG_TARGET_CHANNEL: str = "@your_target_channel"
    TG_BOT_TOKEN: str = ""  # если заполнен, публикация идёт через @BotFather
    TELEGRAM_DRY_RUN: bool = False  # режим проверки конвейера без отправки в сеть
    MODERATION_REQUIRED: bool = False  # при True посты ждут одобрения админа в боте
    # Белый список Telegram ID администраторов, которым разрешено управлять ботом через команды.
    # NoDecode отключает JSON-парсинг по умолчанию, позволяя писать в .env: 654321,123456
    TG_ADMIN_IDS: Annotated[list[int], NoDecode] = []

    # --- AI-оценка важности новостей (1..10) и расписание дайджестов ---
    MIN_IMPORTANCE_SCORE: int = Field(default=1, ge=1, le=10)
    DIGEST_HOUR_UTC: int = Field(default=17, ge=0, le=23)
    DIGEST_LOOKBACK_HOURS: int = Field(default=24, ge=1, le=168)

    # --- Параметры парсинга, планировщика и безопасности ---
    LOG_LEVEL: str = "INFO"
    PARSE_LIMIT: int = Field(default=20, ge=1, le=200)
    PARSE_SINCE_HOURS: int = Field(default=24, ge=1, le=168)
    HTTP_TIMEOUT: float = Field(default=15.0, ge=1.0, le=120.0)
    DEDUP_TTL_DAYS: int = Field(default=7, ge=1, le=365)
    ALLOWED_LANGUAGES: Annotated[list[str], NoDecode] = ["ru", "en"]
    COLLECT_INTERVAL_MINUTES: int = Field(default=30, ge=1, le=1440)

    # Секретный ключ для защиты модифицирующих эндпоинтов (POST / PATCH / DELETE).
    # Если оставить пустым (""), проверка ключа отключается для удобства локальной разработки.
    API_SECRET_KEY: str = ""

    # Окно времени (в часах), за которое проверяются похожие новости (семантический антидубль).
    SEMANTIC_DEDUP_HOURS: int = 48
    # Порог косинусного сходства TF-IDF (от 0.0 до 1.0): всё, что выше — считается пересказом.
    SEMANTIC_SIMILARITY_THRESHOLD: float = 0.55

    SCORER_SYSTEM_PROMPT: str = (
        "Ты — главный редактор технологического и новостного медиа. "
        "Оцени информационную значимость переданной новости по целой шкале от 1 до 10: "
        "1–3: информационный шум, мелкие багфиксы, рекламные анонсы; "
        "4–6: обычные отраслевые новости, полезные статьи, минорные обновления; "
        "7–8: значимые релизы крупных фреймворков/моделей, важные изменения в индустрии; "
        "9–10: прорывные технологические анонсы, критические уязвимости, события мирового масштаба."
    )

    DIGEST_SYSTEM_PROMPT: str = (
        "Ты — шеф-редактор новостного Telegram-канала. "
        "На основе переданного списка отобранных новостей составь структурированный дайджест: "
        "начни с выразительного заголовка и 1 вводной фразы, оформи каждую новость отдельным "
        "пунктом с уместным emoji, краткой сутью (1–2 предложения) и прямой ссылкой на "
        "первоисточник, а в конце добавь короткий вопрос для обсуждения. "
        "Весь текст должен укладываться в 3500 символов."
    )

    DISCOVERY_SYSTEM_PROMPT: str = (
        "Ты — эксперт по медиааналитике, новостным агрегаторам и "
        "техническим источникам информации. "
        "Твоя задача: по описанию требований пользователя подобрать реальные, популярные "
        "и действующие "
        "источники новостей заданного типа (веб-сайты с RSS/Atom лентами или публичные "
        "Telegram-каналы). "
        "Не выдумывай несуществующие адреса — предлагай только реально "
        "существующие крупные ресурсы."
    )

    @field_validator("ALLOWED_LANGUAGES", mode="before")
    @classmethod
    def parse_allowed_languages(cls, v: str | list[str]) -> list[str]:
        """Поддерживает и CSV-строку (ru,en), и JSON-массив (["ru","en"])."""
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            if v.startswith("["):
                parsed = json.loads(v)
                return [str(lang).strip().lower() for lang in parsed if str(lang).strip()]
            return [lang.strip().lower() for lang in v.split(",") if lang.strip()]
        return v

    # Декоратор @field_validator связывает метод с полем TG_ADMIN_IDS.
    # mode="before" означает, что функция запустится ДО стандартной проверки типов Pydantic.
    # Это критически важно: из .env все значения приходят как обычные строки (str),
    # и без mode="before" Pydantic сразу выдал бы ошибку, ожидая готовый список list[int].

    @field_validator("TG_ADMIN_IDS", mode="before")
    @classmethod
    def parse_admin_ids(cls, v: str | list[int] | int | None) -> list[int]:
        """Преобразует значение TG_ADMIN_IDS из .env или кода в единый формат list[int].

        Зачем нужен этот метод:
        В файле .env нельзя хранить типизированные массивы — там всё является текстом.
        Благодаря этому парсеру мы можем задавать администраторов любым удобным способом:
        1) пустая строка: TG_ADMIN_IDS=               -> []
        2) один админ:    TG_ADMIN_IDS=123456789      -> [123456789]
        3) через запятую: TG_ADMIN_IDS=123456789,987  -> [123456789, 987]
        4) JSON-массив:   TG_ADMIN_IDS=[123456789]    -> [123456789]
        """
        # 1. Защита от пустого значения: если переменная не задана (None) или пустая (""),
        # возвращаем пустой список — доступ к командам бота будет закрыт для всех.
        if not v:
            return []

        # 2. Если в .env записано одно число (например, TG_ADMIN_IDS=123456789),
        # библиотека python-dotenv или инициализация в тестах может передать его сразу как int.
        # Оборачиваем одиночное число в список из одного элемента.
        if isinstance(v, int):
            return [v]

        # 3. Если в тестах или коде напрямую передали готовый список (например, ["123", 456]),
        # принудительно приводим каждый элемент к int для единообразия.
        if isinstance(v, list):
            return [int(item) for item in v]

        # 4. Обработка строкового ввода из .env (убираем пробелы по краям).
        raw = str(v).strip()

        # 5. Если строка начинается с '[', значит пользователь записал её в формате JSON-массива
        # (например, TG_ADMIN_IDS=[123456789, 987654321]). Разбираем через json.loads.
        if raw.startswith("["):
            parsed = json.loads(raw)
            return [int(item) for item in parsed]

        # 6. Основной сценарий для .env: разбор CSV-строки с разделителем-запятой
        # (например, "123456789, 987654321").
        # if item.strip() защищает от падения при лишней запятой в конце (например, "123456789,").
        return [int(item.strip()) for item in raw.split(",") if item.strip()]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def DATABASE_URL(self) -> str:
        """Собирает асинхронный DSN для SQLAlchemy (asyncpg) из атомарных переменных."""
        if self.CUSTOM_DATABASE_URL:
            return self.CUSTOM_DATABASE_URL
        user = quote(self.POSTGRES_USER, safe="")
        password = quote(self.POSTGRES_PASSWORD, safe="")
        return (
            f"postgresql+asyncpg://{user}:{password}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def CELERY_BROKER_URL(self) -> str:
        """Собирает AMQP URL для подключения Celery к RabbitMQ с учётом виртуального хоста."""
        user = quote(self.RABBITMQ_USER, safe="")
        password = quote(self.RABBITMQ_PASSWORD, safe="")
        vhost = quote(self.RABBITMQ_VHOST, safe="")
        return f"amqp://{user}:{password}@{self.RABBITMQ_HOST}:{self.RABBITMQ_PORT}/{vhost}"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def REDIS_URL(self) -> str:
        """Собирает URL для подключения Redis в качестве хранилища результатов Celery."""
        return f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def DEBUG(self) -> bool:
        """Возвращает True, если уровень логирования установлен в DEBUG."""
        return self.LOG_LEVEL.upper() == "DEBUG"

    model_config = SettingsConfigDict(
        env_file=".env" if "pytest" not in sys.modules else None,
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )


settings = Settings()
