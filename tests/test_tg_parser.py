"""Тесты асинхронного парсера публичных Telegram-каналов."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Keyword, Source, SourceType
from app.news_parser.telegram import parse_telegram_sources


@dataclass
class FakeTgMessage:
    """Имитация сообщения Telethon для модульного тестирования."""

    id: int
    message: str | None
    date: datetime


class FakeTelegramClient:
    """Имитация клиента Telethon с заранее заданным набором сообщений."""

    def __init__(self, messages: list[FakeTgMessage]) -> None:
        self._messages = messages

    async def iter_messages(self, entity: str, limit: int = 20):
        """Асинхронно возвращает заранее подготовленные тестовые сообщения."""
        for msg in self._messages[:limit]:
            yield msg


async def test_parse_telegram_sources(db_session: AsyncSession):
    """Проверка фильтрации постов из Telegram, сохранения raw_text и дедупликации."""
    source = Source(
        type=SourceType.TG,
        name="Python News TG",
        url="@python_news_channel",
        enabled=True,
    )
    keyword = Keyword(word="python")
    db_session.add_all([source, keyword])
    await db_session.commit()

    now = datetime.now(UTC)
    fake_client = FakeTelegramClient(
        messages=[
            FakeTgMessage(
                id=42,
                message="Вышел Python 3.13.2\nПодробности обновления стандартной библиотеки.",
                date=now,
            ),
            FakeTgMessage(
                id=43,
                message="Реклама курсов по дизайну интерьеров",
                date=now,
            ),
            FakeTgMessage(
                id=44,
                message=None,
                date=now,
            ),
        ]
    )

    items = await parse_telegram_sources(db_session, client=fake_client)
    assert len(items) == 1
    assert items[0].title == "Вышел Python 3.13.2"
    assert items[0].url == "https://t.me/python_news_channel/42"
    assert items[0].raw_text is not None
    assert "стандартной библиотеки" in items[0].raw_text

    # Повторный запуск по тем же сообщениям не должен создавать дубли
    second_run = await parse_telegram_sources(db_session, client=fake_client)
    assert second_run == []
