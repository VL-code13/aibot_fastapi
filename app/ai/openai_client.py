"""Асинхронный клиент OpenAI API для генерации текстов постов."""

import logging

from openai import APIConnectionError, APIError, AsyncOpenAI, RateLimitError

from app.config import settings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "Ты — опытный редактор технологического Telegram-канала. "
    "Сделай краткое, интересное описание новости для Telegram-канала, "
    "добавь emoji, call to action. Пиши живым, лаконичным языком без воды."
)


class AIGenerationError(Exception):
    """Исключение при сбое обращения к API нейросети (лимиты, сеть, ошибка сервера)."""


class OpenAIGeneratorClient:
    """Обёртка над AsyncOpenAI с обработкой rate limit и сетевых ошибок."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self.model = model or settings.OPENAI_MODEL
        self.client = client or AsyncOpenAI(api_key=api_key or settings.OPENAI_API_KEY)

    async def generate_telegram_post(self, source_text: str) -> str:
        """Отправляет исходный текст новости в OpenAI и возвращает готовый пост."""
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": source_text},
                ],
                temperature=settings.OPENAI_TEMPERATURE,
                max_tokens=settings.OPENAI_MAX_TOKENS,
            )
        except RateLimitError as exc:
            logger.warning("Превышен лимит запросов OpenAI API: %s", exc)
            raise AIGenerationError(f"OpenAI rate limit exceeded: {exc}") from exc
        except APIConnectionError as exc:
            logger.warning("Ошибка соединения с OpenAI API: %s", exc)
            raise AIGenerationError(f"OpenAI connection error: {exc}") from exc
        except APIError as exc:
            logger.error("Внутренняя ошибка OpenAI API: %s", exc)
            raise AIGenerationError(f"OpenAI API error: {exc}") from exc

        content = response.choices[0].message.content if response.choices else None
        if not content or not content.strip():
            raise AIGenerationError("OpenAI вернул пустой ответ при генерации поста")

        return content.strip()
