"""AI-подбор и сетевая верификация уникальных источников новостей (RSS-сайтов и TG-каналов)."""

import json
import logging
import re
from urllib.parse import urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup
from openai import APIError, AsyncOpenAI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.discovery_session import SourceCandidate
from app.ai.openai_client import AIGenerationError
from app.api.schemas import validate_safe_source_url
from app.config import settings
from app.models import Source, SourceType
from app.news_parser.rss_discovery import discover_rss_feed_url
from app.news_parser.sites import fetch_rss_feed

logger = logging.getLogger(__name__)

# Системная инструкция для нейросети при подборе кандидатов в JSON-формате.
_DISCOVERY_JSON_FORMAT_GUARD = (
    "\n\nПРАВИЛА ФОРМАТА ОТВЕТА:\n"
    "1. Верни ответ СТРОГО в виде валидного JSON-объекта формата:\n"
    '   {"candidates": [{"name": "Название", "url": "Адрес", "reason": "Почему подходит"}]}\n'
    "2. Для типа 'site' в поле 'url' указывай прямой адрес RSS/Atom-ленты или главный домен сайта "
    "(начинающийся с https://).\n"
    "3. Для типа 'tg' в поле 'url' указывай публичный username канала в формате @channel_name.\n"
    "4. Никогда не включай в ответ источники из списка исключений (excluded_urls)."
)

# Регулярное выражение для проверки валидного публичного username в Telegram.
_TG_USERNAME_RE = re.compile(r"^@[a-zA-Z][a-zA-Z0-9_]{3,31}$")


def normalize_source_identifier(raw_url: str, source_type: SourceType) -> str:
    """Приводит URL сайта или @username Telegram-канала к единому виду для сравнения на дубли."""
    cleaned = raw_url.strip()
    if source_type == SourceType.TG:
        if cleaned.startswith(("https://t.me/", "http://t.me/")):
            parts = urlsplit(cleaned)
            slug = parts.path.strip("/").split("/")[0]
            return f"@{slug}" if slug else cleaned
        return cleaned

    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower() or "https"
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, parts.query, ""))


async def verify_telegram_channel(
    raw_ref: str,
    timeout: float = 10.0,
) -> tuple[str, str] | None:
    """Проверяет доступность публичного Telegram-канала через веб-превью t.me/s/<username>.

    Возвращает кортеж (канонический_@username, строка_с_подписчиками) или None, если канал
    не существует, является приватным или недоступен.
    """
    normalized = normalize_source_identifier(raw_ref, SourceType.TG)
    if not _TG_USERNAME_RE.match(normalized):
        return None

    username = normalized[1:]
    preview_url = f"https://t.me/s/{username}"
    headers = {"User-Agent": "AIBotNewsParser/0.1 (+https://github.com/VL-code13/aibot_fastapi)"}

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(preview_url, headers=headers)
            if response.status_code != 200:
                return None

            soup = BeautifulSoup(response.text, "html.parser")
            # У существующего публичного канала на странице t.me/s/<username> всегда есть блок info.
            info_block = soup.find("div", class_="tgme_channel_info")
            if info_block is None:
                return None

            subs_el = info_block.find("div", class_="tgme_channel_info_counter")
            subs_text = subs_el.get_text(" ", strip=True) if subs_el else "публичный канал"
            return normalized, subs_text
    except Exception as exc:
        logger.debug("Ошибка проверки Telegram-канала %s: %s", normalized, exc)
        return None


async def verify_single_candidate(
    raw_name: str,
    raw_url: str,
    reason: str,
    source_type: SourceType,
) -> SourceCandidate | None:
    """Проверяет безопасность и фактическую работоспособность одного кандидата от AI."""
    name = raw_name.strip() or raw_url.strip()
    if source_type == SourceType.TG:
        verified_tg = await verify_telegram_channel(raw_url)
        if verified_tg is None:
            return None
        canonical_username, subs_info = verified_tg
        return SourceCandidate(
            name=name,
            type=SourceType.TG,
            url=canonical_username,
            reason=reason.strip(),
            meta=subs_info,
        )

    # Для веб-сайта сначала проверяем SSRF-безопасность, затем находим/валидируем RSS-ленту.
    try:
        safe_url = validate_safe_source_url(raw_url, source_type=SourceType.SITE)
    except ValueError:
        return None

    feed_url = await discover_rss_feed_url(safe_url)
    if not feed_url:
        return None

    try:
        feed = await fetch_rss_feed(feed_url, timeout=8.0, max_retries=1)
        entries_count = len(feed.entries)
        if entries_count == 0:
            return None
    except Exception:
        return None

    return SourceCandidate(
        name=name,
        type=SourceType.SITE,
        url=feed_url,
        reason=reason.strip(),
        meta=f"RSS проверен ({entries_count} записей)",
    )


class AISourceDiscoverer:
    """Сервис подбора ровно N уникальных и верифицированных источников по описанию."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self.model = model or settings.OPENAI_MODEL
        self.client = client or AsyncOpenAI(
            api_key=api_key or settings.OPENAI_API_KEY,
            timeout=settings.HTTP_TIMEOUT,
        )

    def _build_discovery_system_prompt(self) -> str:
        """Объединяет настраиваемый промпт из .env с техническим форматом JSON-ответа."""
        base_prompt = settings.DISCOVERY_SYSTEM_PROMPT.strip()
        return f"{base_prompt}{_DISCOVERY_JSON_FORMAT_GUARD}"

    async def _ask_llm_for_candidates(
        self,
        query: str,
        source_type: SourceType,
        batch_size: int,
        excluded_identifiers: set[str],
    ) -> list[dict[str, str]]:
        """Запрашивает у нейросети порцию кандидатов в строгом JSON-формате."""
        type_label = (
            "веб-сайты с RSS/Atom лентами (type='site')"
            if source_type == SourceType.SITE
            else "публичные Telegram-каналы (type='tg', формат @username)"
        )
        excluded_sample = sorted(excluded_identifiers)[:60]
        user_prompt = (
            f"Требования к источникам: {query.strip()}\n"
            f"Тип источников: {type_label}\n"
            f"Количество кандидатов для подбора: {batch_size}\n"
            f"Список уже добавленных или просмотренных адресов (НЕ предлагать их повторно): "
            f"{json.dumps(excluded_sample, ensure_ascii=False)}"
        )

        request_kwargs: dict[str, object] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": self._build_discovery_system_prompt()},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "max_completion_tokens": 1200,
        }
        if not self.model.startswith(("gpt-5", "o1", "o3", "o4")):
            request_kwargs["temperature"] = 0.4

        try:
            response = await self.client.chat.completions.create(**request_kwargs)
        except APIError as exc:
            raise AIGenerationError(f"Ошибка AI при поиске источников: {exc}") from exc

        raw_content = response.choices[0].message.content if response.choices else ""
        if not raw_content:
            return []

        try:
            parsed = json.loads(raw_content)
        except json.JSONDecodeError as exc:
            logger.warning("AI вернул невалидный JSON при поиске источников: %s", exc)
            return []

        candidates = parsed.get("candidates", [])
        return candidates if isinstance(candidates, list) else []

    async def discover_unique_sources(
        self,
        db: AsyncSession,
        *,
        query: str,
        source_type: SourceType,
        limit: int = 5,
        profile_id: int | None = None,
        extra_excluded_urls: list[str] | None = None,
        max_rounds: int = 3,
    ) -> list[SourceCandidate]:
        """Подбирает до `limit` (N) уникальных проверенных источников, которых ещё нет в БД."""
        # 1. Загружаем все уже существующие источники в рамках целевого профиля
        # (или profile_id=None).
        stmt = select(Source.url).where(Source.type == source_type)
        if profile_id is None:
            stmt = stmt.where(Source.profile_id.is_(None))
        else:
            stmt = stmt.where(Source.profile_id == profile_id)

        existing_rows = await db.execute(stmt)
        excluded_normalized: set[str] = {
            normalize_source_identifier(url, source_type).lower()
            for url in existing_rows.scalars().all()
        }
        for url in extra_excluded_urls or []:
            excluded_normalized.add(normalize_source_identifier(url, source_type).lower())

        collected: list[SourceCandidate] = []

        for _round_idx in range(max_rounds):
            remaining = limit - len(collected)
            if remaining <= 0:
                break

            # Запрашиваем с небольшим запасом, так как часть ссылок может оказаться дублями или 404.
            batch_size = min(remaining + 3, 10)
            raw_candidates = await self._ask_llm_for_candidates(
                query=query,
                source_type=source_type,
                batch_size=batch_size,
                excluded_identifiers=excluded_normalized,
            )
            if not raw_candidates:
                break

            for item in raw_candidates:
                if len(collected) >= limit:
                    break
                if not isinstance(item, dict):
                    continue

                raw_url = str(item.get("url") or "").strip()
                raw_name = str(item.get("name") or "").strip()
                reason = str(item.get("reason") or "").strip()
                if not raw_url:
                    continue

                pre_norm = normalize_source_identifier(raw_url, source_type).lower()
                if pre_norm in excluded_normalized:
                    continue
                excluded_normalized.add(pre_norm)

                verified = await verify_single_candidate(
                    raw_name=raw_name,
                    raw_url=raw_url,
                    reason=reason,
                    source_type=source_type,
                )
                if verified is None:
                    continue

                # Повторно сверяем итоговый канонический URL (после RSS Auto-Discovery).
                final_norm = normalize_source_identifier(verified.url, source_type).lower()
                if final_norm in excluded_normalized and final_norm != pre_norm:
                    continue
                excluded_normalized.add(final_norm)

                collected.append(verified)

        return collected
