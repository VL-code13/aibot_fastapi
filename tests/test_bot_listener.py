"""Модульные и интеграционные тесты обработчика команд Telegram-бота."""

from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.telegram import bot_listener


@pytest.mark.asyncio
async def test_bot_commands_keywords_flow(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет добавление, просмотр, дубликат и удаление ключевых слов через команды бота."""

    class _DummySessionCtx:
        async def __aenter__(self) -> AsyncSession:
            return db_session

        async def __aexit__(self, *args: object) -> None:
            pass

    monkeypatch.setattr(bot_listener, "AsyncSessionLocal", lambda: _DummySessionCtx())

    # 1. Изначально список ключевых слов пуст
    res_empty = await bot_listener.handle_command("/list_kw")
    assert "пуст" in res_empty

    # 2. Добавляем новое ключевое слово (проверяем нормализацию регистра)
    res_add = await bot_listener.handle_command("/add_kw FastAPI")
    assert "«fastapi» добавлено" in res_add

    # 3. Попытка добавить дубликат корректно обрабатывается без падения
    res_dup = await bot_listener.handle_command("/add_kw fastapi")
    assert "уже есть" in res_dup

    # 4. Проверяем отображение в списке
    res_list = await bot_listener.handle_command("/list_kw")
    assert "• fastapi" in res_list

    # 5. Удаляем ключевое слово
    res_del = await bot_listener.handle_command("/del_kw fastapi")
    assert "удалено" in res_del


@pytest.mark.asyncio
async def test_bot_command_collect() -> None:
    """Проверяет постановку задачи сбора новостей в очередь Celery по команде /collect."""
    mock_task = MagicMock(id="test-celery-uuid-123")
    with patch.object(
        bot_listener.collect_sites_task,
        "delay",
        return_value=mock_task,
    ) as mock_delay:
        reply = await bot_listener.handle_command("/collect")

    mock_delay.assert_called_once()
    assert "test-celery-uuid-123" in reply


def test_truncate_telegram_message() -> None:
    """Проверяет обрезку слишком длинных сообщений по границе слова с сохранением лимита 4096."""
    from app.utils import TELEGRAM_MAX_MESSAGE_LENGTH, truncate_telegram_message

    short_text = "Короткое сообщение"
    assert truncate_telegram_message(short_text) == short_text

    long_text = ("Длинное слово " * 400).strip()
    assert len(long_text) > TELEGRAM_MAX_MESSAGE_LENGTH

    truncated = truncate_telegram_message(long_text)
    assert len(truncated) <= TELEGRAM_MAX_MESSAGE_LENGTH
    assert truncated.endswith("…")
    # Убеждаемся, что обрезка произошла по пробелу, а не посреди слова
    assert truncated[:-1].endswith("слово")


@pytest.mark.asyncio
async def test_bot_commands_sources_flow(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет добавление, SSRF-блокировку, просмотр и удаление источников через команды бота."""

    class _DummySessionCtx:
        async def __aenter__(self) -> AsyncSession:
            return db_session

        async def __aexit__(self, *args: object) -> None:
            pass

    monkeypatch.setattr(bot_listener, "AsyncSessionLocal", lambda: _DummySessionCtx())

    # 1. Изначально список источников пуст
    res_empty = await bot_listener.handle_command("/list_src")
    assert "пуст" in res_empty

    # 2. Попытка добавить внутренний адрес отклоняется SSRF-валидатором
    res_ssrf = await bot_listener.handle_command("/add_src http://127.0.0.1:8000/secret")
    assert "отклонён" in res_ssrf

    # 3. Успешное добавление публичной RSS-ленты с названием
    res_add = await bot_listener.handle_command(
        "/add_src https://habr.com/ru/rss/articles/ Habr Все"
    )
    assert "«Habr Все» добавлен" in res_add

    # 4. Повторное добавление той же ссылки сообщает о дубликате
    res_dup = await bot_listener.handle_command("/add_src https://habr.com/ru/rss/articles/")
    assert "уже существует" in res_dup

    # 5. Список отображает добавленный источник с ID #1
    res_list = await bot_listener.handle_command("/list_src")
    assert "#1 [site] Habr Все" in res_list

    # 6. Удаление источника по ID
    res_del = await bot_listener.handle_command("/del_src 1")
    assert "удалён" in res_del


@pytest.mark.asyncio
async def test_bot_persistent_keyboard_buttons(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Проверяет срабатывание постоянных кнопок нижней клавиатуры бота."""

    class _DummySessionCtx:
        async def __aenter__(self) -> AsyncSession:
            return db_session

        async def __aexit__(self, *args: object) -> None:
            pass

    monkeypatch.setattr(bot_listener, "AsyncSessionLocal", lambda: _DummySessionCtx())

    # 1. Кнопка «🔑 Ключевые слова»
    res_kw = await bot_listener.handle_command(bot_listener.BTN_KEYWORDS)
    assert "ключевых слов" in res_kw.lower()

    # 2. Кнопка «📡 Источники»
    res_src = await bot_listener.handle_command(bot_listener.BTN_SOURCES)
    assert "источников" in res_src.lower()

    # 3. Кнопка «🚀 Собрать новости»
    mock_task = MagicMock(id="btn-collect-uuid-999")
    with patch.object(
        bot_listener.collect_sites_task,
        "delay",
        return_value=mock_task,
    ) as mock_delay:
        res_collect = await bot_listener.handle_command(bot_listener.BTN_COLLECT)

    mock_delay.assert_called_once()
    assert "btn-collect-uuid-999" in res_collect
