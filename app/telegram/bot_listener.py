"""Фоновый обработчик входящих команд и кнопок Telegram-бота через Long Polling."""

import asyncio
import logging
from urllib.parse import urlparse

import httpx
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.api.schemas import SourceCreate
from app.config import settings
from app.database import AsyncSessionLocal
from app.models import Keyword, Source, SourceType
from app.tasks import collect_sites_task
from app.utils import truncate_telegram_message

logger = logging.getLogger(__name__)

# Таймаут длинного опроса (Long Polling) в секундах
_POLL_TIMEOUT = 30

# Тексты постоянных кнопок нижней клавиатуры (ReplyKeyboardMarkup)
BTN_KEYWORDS = "🔑 Ключевые слова"
BTN_SOURCES = "📡 Источники"
BTN_COLLECT = "🚀 Собрать новости"

# Соответствие текста кнопки слэш-команде
_BUTTON_TO_COMMAND: dict[str, str] = {
    BTN_KEYWORDS: "/list_kw",
    BTN_SOURCES: "/list_src",
    BTN_COLLECT: "/collect",
}

# Постоянная нижняя клавиатура Telegram (закрепляется под полем ввода сообщения)
_MAIN_KEYBOARD: dict[str, object] = {
    "keyboard": [
        [{"text": BTN_KEYWORDS}, {"text": BTN_SOURCES}],
        [{"text": BTN_COLLECT}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}


async def _register_bot_commands(client: httpx.AsyncClient) -> None:
    """Регистрирует список команд в синей кнопке Menu интерфейса Telegram (метод setMyCommands)."""
    url = f"https://api.telegram.org/bot{settings.TG_BOT_TOKEN}/setMyCommands"
    commands = [
        {"command": "list_src", "description": "Список источников новостей"},
        {"command": "add_src", "description": "Добавить RSS-источник"},
        {"command": "del_src", "description": "Удалить источник по ID"},
        {"command": "list_kw", "description": "Список активных ключевых слов"},
        {"command": "add_kw", "description": "Добавить ключевое слово"},
        {"command": "del_kw", "description": "Удалить ключевое слово"},
        {"command": "collect", "description": "Запустить сбор новостей с сайтов"},
        {"command": "help", "description": "Справка по командам бота"},
    ]
    try:
        response = await client.post(url, json={"commands": commands}, timeout=10.0)
        response.raise_for_status()
        logger.info("Команды меню бота успешно зарегистрированы в Telegram.")
    except httpx.HTTPError as exc:
        logger.warning("Не удалось зарегистрировать команды меню: %s", exc)


async def _send_reply(client: httpx.AsyncClient, chat_id: int, text: str) -> None:
    """Отправляет ответное сообщение и закрепляет постоянную клавиатуру в чате."""
    url = f"https://api.telegram.org/bot{settings.TG_BOT_TOKEN}/sendMessage"
    safe_text = truncate_telegram_message(text)
    try:
        response = await client.post(
            url,
            json={
                "chat_id": chat_id,
                "text": safe_text,
                "reply_markup": _MAIN_KEYBOARD,
            },
            timeout=10.0,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.error("Ошибка отправки ответа в Telegram (chat_id=%s): %s", chat_id, exc)


async def handle_command(text: str) -> str:
    """Разбирает команду или нажатие постоянной кнопки и возвращает ответ."""
    cleaned = text.strip()
    # Если пользователь нажал на постоянную кнопку — преобразуем её текст в команду.
    normalized_text = _BUTTON_TO_COMMAND.get(cleaned, cleaned)

    parts = normalized_text.split(maxsplit=1)
    command = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if command in ("/start", "/help"):
        return (
            "🤖 Управление ботом AI News Publisher:\n\n"
            "Используйте кнопки внизу экрана или команды:\n\n"
            "📡 Источники новостей:\n"
            "/list_src — список всех источников\n"
            "/add_src <url> [название] — добавить RSS-ленту\n"
            "/del_src <id> — удалить источник по ID\n\n"
            "🔑 Ключевые слова:\n"
            "/list_kw — список активных ключевых слов\n"
            "/add_kw <слово> — добавить ключевое слово\n"
            "/del_kw <слово> — удалить ключевое слово\n\n"
            "⚙️ Действия:\n"
            "/collect — запустить внеочередной сбор новостей с сайтов"
        )

    if command == "/list_src":
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Source).order_by(Source.id))
            sources = list(result.scalars().all())
        if not sources:
            return "📭 Список источников пуст. Добавьте RSS-ленту командой /add_src <url>"
        lines = []
        for src in sources:
            mark = "✅" if src.enabled else "⏸"
            lines.append(f"{mark} #{src.id} [{src.type.value}] {src.name}\n   {src.url}")
        return f"📡 Источники новостей ({len(sources)}):\n" + "\n".join(lines)

    if command == "/add_src":
        if not arg:
            return (
                "⚠️ Укажите ссылку на RSS-ленту после команды.\n"
                "Пример: /add_src https://habr.com/ru/rss/articles/ Habr Все"
            )
        src_parts = arg.split(maxsplit=1)
        raw_url = src_parts[0].strip()
        parsed_host = urlparse(raw_url).netloc or raw_url
        name = src_parts[1].strip() if len(src_parts) > 1 else parsed_host

        try:
            validated = SourceCreate(
                type=SourceType.SITE,
                name=name,
                url=raw_url,
                enabled=True,
            )
        except ValidationError as exc:
            first_err = exc.errors()[0].get("msg", "Некорректный адрес источника")
            return f"⛔ Источник отклонён: {first_err}"

        async with AsyncSessionLocal() as db:
            dup_stmt = select(Source.id).where(
                Source.url == validated.url,
                Source.profile_id.is_(None),
            )
            if (await db.execute(dup_stmt)).scalar_one_or_none() is not None:
                return f"ℹ️ Источник с таким URL уже существует: {validated.url}"

            source = Source(**validated.model_dump())
            db.add(source)
            try:
                await db.commit()
                await db.refresh(source)
                return f"✅ Источник #{source.id} «{source.name}» добавлен:\n{source.url}"
            except IntegrityError:
                await db.rollback()
                return f"ℹ️ Источник с адресом {validated.url} уже существует."

    if command == "/del_src":
        if not arg or not arg.isdigit():
            return "⚠️ Укажите числовой ID источника. Пример: /del_src 1"
        source_id = int(arg)
        async with AsyncSessionLocal() as db:
            result = await db.execute(delete(Source).where(Source.id == source_id))
            await db.commit()
            if result.rowcount:
                return f"🗑 Источник #{source_id} удалён."
            return f"❓ Источник #{source_id} не найден в базе."

    if command == "/list_kw":
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Keyword.word).order_by(Keyword.word))
            words = list(result.scalars().all())
        if not words:
            return "📭 Список ключевых слов пуст (фильтр отключён, собираются все новости)."
        formatted = "\n".join(f"• {w}" for w in words)
        return f"🔑 Активные ключевые слова ({len(words)}):\n{formatted}"

    if command == "/add_kw":
        if not arg:
            return "⚠️ Укажите ключевое слово после команды. Пример: /add_kw python"
        word = arg.lower()
        async with AsyncSessionLocal() as db:
            db.add(Keyword(word=word))
            try:
                await db.commit()
                return f"✅ Ключевое слово «{word}» добавлено."
            except IntegrityError:
                await db.rollback()
                return f"ℹ️ Слово «{word}» уже есть в списке."

    if command == "/del_kw":
        if not arg:
            return "⚠️ Укажите слово для удаления. Пример: /del_kw python"
        word = arg.lower()
        async with AsyncSessionLocal() as db:
            result = await db.execute(delete(Keyword).where(Keyword.word == word))
            await db.commit()
            if result.rowcount:
                return f"🗑 Ключевое слово «{word}» удалено."
            return f"❓ Слово «{word}» не найдено в базе."

    if command == "/collect":
        task = await asyncio.to_thread(collect_sites_task.delay)
        return f"🚀 Сбор новостей запущен в фоне.\nID задачи: {task.id}"

    return "🤔 Неизвестная команда. Нажмите кнопку внизу или отправьте /help."


async def run_polling_loop() -> None:
    """Бесконечный цикл опроса входящих сообщений Telegram (Long Polling)."""
    if not settings.TG_BOT_TOKEN:
        logger.error("TG_BOT_TOKEN не задан. Остановка слушателя команд.")
        return

    logger.info(
        "Запуск слушателя команд Telegram. Разрешённые админы: %s",
        settings.TG_ADMIN_IDS or "НЕ ЗАДАНЫ (доступ закрыт для всех!)",
    )

    offset = 0
    base_url = f"https://api.telegram.org/bot{settings.TG_BOT_TOKEN}/getUpdates"

    async with httpx.AsyncClient() as client:
        await _register_bot_commands(client)

        while True:
            try:
                response = await client.get(
                    base_url,
                    params={"offset": offset, "timeout": _POLL_TIMEOUT},
                    timeout=_POLL_TIMEOUT + 10.0,
                )
                response.raise_for_status()
                payload = response.json()

                for update in payload.get("result", []):
                    offset = update["update_id"] + 1
                    message = update.get("message")
                    if not message or "text" not in message:
                        continue

                    user_id = message.get("from", {}).get("id")
                    chat_id = message["chat"]["id"]
                    text = message["text"]

                    if user_id not in settings.TG_ADMIN_IDS:
                        logger.warning("Попытка доступа от неавторизованного user_id=%s", user_id)
                        await _send_reply(client, chat_id, "⛔ Доступ запрещён.")
                        continue

                    # Обрабатываем как слэш-команды (/...), так и нажатия постоянных кнопок
                    if text.startswith("/") or text.strip() in _BUTTON_TO_COMMAND:
                        reply_text = await handle_command(text)
                        await _send_reply(client, chat_id, reply_text)

            except httpx.HTTPError as exc:
                logger.warning("Сетевая ошибка при опросе Telegram API: %s. Пауза 5 сек...", exc)
                await asyncio.sleep(5)
            except Exception as exc:
                logger.exception("Непредвиденная ошибка в цикле polling: %s", exc)
                await asyncio.sleep(5)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    asyncio.run(run_polling_loop())
