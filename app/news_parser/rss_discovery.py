"""Автоматическое обнаружение (Auto-Discovery) RSS/Atom-лент по URL веб-сайта."""

import asyncio
import logging
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from app.api.schemas import validate_safe_source_url
from app.models import SourceType
from app.news_parser.sites import fetch_rss_feed

logger = logging.getLogger(__name__)

# MIME-типы, которыми сайты помечают ссылки на RSS и Atom фиды в теге <link rel="alternate">.
_FEED_MIME_TYPES = frozenset(
    {
        "application/rss+xml",
        "application/atom+xml",
        "application/rdf+xml",
        "application/xml",
        "text/xml",
    }
)

# Стандартные пути, по которым многие CMS (WordPress, Ghost, Habr, СМИ) отдают ленты новостей.
_COMMON_FEED_PATHS = (
    "/rss",
    "/feed",
    "/rss.xml",
    "/atom.xml",
    "/feed.xml",
    "/index.xml",
)

# Ограничиваем размер скачиваемой HTML-страницы (1 МБ) при поиске <link rel="alternate">.
_MAX_HTML_BYTES = 1024 * 1024


def _extract_feed_links_from_html(html: str, base_url: str) -> list[str]:
    """Извлекает из HTML-разметки все альтернативные ссылки на RSS/Atom фиды."""
    soup = BeautifulSoup(html, "html.parser")
    found: list[str] = []
    seen: set[str] = set()

    for link_tag in soup.find_all("link", href=True):
        rel_values = [r.lower() for r in (link_tag.get("rel") or [])]
        mime_type = (link_tag.get("type") or "").strip().lower()
        if "alternate" not in rel_values or mime_type not in _FEED_MIME_TYPES:
            continue

        # Преобразуем относительные ссылки (например, "/rss/all/") в абсолютные.
        absolute_url = urljoin(base_url, str(link_tag["href"]).strip())
        if absolute_url not in seen:
            seen.add(absolute_url)
            found.append(absolute_url)

    return found


async def _fetch_html_head_safe(url: str, timeout: float = 10.0) -> str | None:
    """Скачивает HTML-страницу с проверкой SSRF и ограничением объёма до 1 МБ."""
    try:
        safe_url = validate_safe_source_url(url, source_type=SourceType.SITE)
    except ValueError:
        return None

    headers = {"User-Agent": "AIBotNewsParser/0.1 (+https://github.com/VL-code13/aibot_fastapi)"}
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                async with client.stream("GET", safe_url, headers=headers) as response:
                    response.raise_for_status()
                    # После редиректов повторно проверяем конечный URL на SSRF-безопасность.
                    validate_safe_source_url(str(response.url), source_type=SourceType.SITE)

                    content_type = (response.headers.get("Content-Type") or "").lower()
                    if "html" not in content_type and "xml" not in content_type:
                        return None

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > _MAX_HTML_BYTES:
                            break
                        chunks.append(chunk)

                    encoding = response.encoding or "utf-8"
                    return b"".join(chunks).decode(encoding, errors="replace")
    except Exception as exc:
        logger.debug("Не удалось загрузить HTML для RSS auto-discovery (%s): %s", url, exc)
        return None


async def _is_valid_rss_endpoint(candidate_url: str, timeout: float = 8.0) -> bool:
    """Проверяет, что адрес безопасен (SSRF) и отдаёт непустой валидный RSS/Atom фид."""
    try:
        safe_url = validate_safe_source_url(candidate_url, source_type=SourceType.SITE)
        feed = await fetch_rss_feed(safe_url, timeout=timeout, max_retries=1)
        return bool(feed.entries)
    except Exception:
        return False


async def discover_rss_feed_url(url: str, timeout: float = 10.0) -> str | None:
    """Находит прямой рабочий URL RSS/Atom-ленты по ссылке на фид или главную страницу сайта.

    Алгоритм:
    1. Проверяет, не является ли переданный URL уже готовой рабочей RSS-лентой.
    2. Если это HTML-страница, ищет теги <link rel="alternate" type="application/rss+xml">.
    3. Если в HTML тегов нет, перебирает стандартные пути (/rss, /feed, /rss.xml, /atom.xml).
    """
    try:
        safe_url = validate_safe_source_url(url, source_type=SourceType.SITE)
    except ValueError:
        return None

    # 1. Быстрая проверка: возможно, ссылка уже ведёт напрямую на RSS/Atom фид.
    if await _is_valid_rss_endpoint(safe_url, timeout=timeout):
        return safe_url

    # 2. Скачиваем HTML главной страницы и ищем мета-теги <link rel="alternate">.
    html = await _fetch_html_head_safe(safe_url, timeout=timeout)
    candidates: list[str] = []
    if html:
        candidates.extend(_extract_feed_links_from_html(html, base_url=safe_url))

    # 3. Добавляем стандартные суффиксы от корня домена как запасные варианты.
    parts = urlsplit(safe_url)
    root_url = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    for path in _COMMON_FEED_PATHS:
        guessed = f"{root_url}{path}"
        if guessed not in candidates:
            candidates.append(guessed)

    # Проверяем кандидатов по очереди (ограничиваем первыми 6, чтобы не задерживать ответ).
    for candidate in candidates[:6]:
        if await _is_valid_rss_endpoint(candidate, timeout=timeout):
            return candidate

    return None
