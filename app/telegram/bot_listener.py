"""Фоновый обработчик входящих команд Telegram-бота через Long Polling (getUpdates)."""

import asyncio
import logging

import httpx
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import Keyword
from app.tasks import collect_sites_task
from app.utils import truncate_telegram_message

logger = logging.getLogger(__name__)

# Таймаут длинного опроса (Long Polling) в секундах:
# сервер Telegram удерживает HTTP-соединение открытым до 30с и отвечает сразу при новом сообщении
_POLL_TIMEOUT = 30


async def _register_bot_commands(client: httpx.AsyncClient) -> None:
    """Регистрирует список команд в синей кнопке Menu интерфейса Telegram (метод setMyCommands)."""
    url = f"https://api.telegram.org/bot{settings.TG_BOT_TOKEN}/setMyCommands"
    # В Telegram Bot API имена команд передаются в нижнем регистре без ведущего слэша '/'.
    commands = [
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
    """Отправляет ответное текстовое сообщение пользователю через Telegram Bot API."""
    url = f"https://api.telegram.org/bot{settings.TG_BOT_TOKEN}/sendMessage"
    safe_text = truncate_telegram_message(text)
    try:
        response = await client.post(
            url,
            json={"chat_id": chat_id, "text": safe_text},
            timeout=10.0,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.error("Ошибка отправки ответа в Telegram (chat_id=%s): %s", chat_id, exc)


async def handle_command(text: str) -> str:
    """Разбирает команду администратора, выполняет действие в БД/Celery и возвращает ответ."""
    parts = text.strip().split(maxsplit=1)
    command = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if command in ("/start", "/help"):
        return (
            "🤖 Управление ботом AI News Publisher:\n\n"
            "/list_kw — список активных ключевых слов\n"
            "/add_kw <слово> — добавить ключевое слово\n"
            "/del_kw <слово> — удалить ключевое слово\n"
            "/collect — запустить внеочередной сбор новостей с сайтов"
        )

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

    return "🤔 Неизвестная команда. Отправьте /help для просмотра доступных команд."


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

                    if text.startswith("/"):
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
