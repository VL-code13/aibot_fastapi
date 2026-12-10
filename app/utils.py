"""Вспомогательные чистые функции: очистка HTML, дедупликация и фильтры до вызова AI."""

import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from langdetect import DetectorFactory, LangDetectException, detect

# Фиксируем seed генератора случайных чисел, чтобы детектор языка работал детерминированно.
DetectorFactory.seed = 0

# Префиксы и точные имена query-параметров аналитики, не влияющих на содержимое статьи.
_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAM_EXACT = frozenset({"fbclid", "gclid", "yclid", "ymclid", "ref", "referrer"})


def clean_html(raw_html: str) -> str:
    """Извлекает чистый текст из HTML-разметки RSS и нормализует пробелы."""
    if not raw_html:
        return ""
    # BeautifulSoup корректно декодирует HTML-сущности (&nbsp;, &quot;) и удаляет теги.
    # Заменяем неразрывные пробелы (\xa0 от &nbsp;) и извлекаем текст без вставки лишних пробелов.
    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text().replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def normalize_url(url: str) -> str:
    """Приводит URL к каноническому виду: убирает трекинг-метки (utm_*) и якоря (#...)."""
    raw = url.strip()
    if not raw:
        return ""

    # Разбираем URL на 5 компонентов: (scheme, netloc, path, query, fragment).
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    # Убираем завершающий слэш, чтобы /news/ и /news давали одинаковый отпечаток.
    path = parts.path.rstrip("/")

    # Оставляем только значимые параметры запроса (например, ?id=42 или ?page=2),
    # отбрасывая трекинг-хвосты, и сортируем пары для независимости от порядка параметров.
    clean_query_pairs = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith(_TRACKING_PARAM_PREFIXES)
        and k.lower() not in _TRACKING_PARAM_EXACT
    )
    clean_query = urlencode(clean_query_pairs)

    # Якорь fragment ("") всегда отбрасываем, так как он указывает на блок внутри той же страницы.
    return urlunsplit((scheme, netloc, path, clean_query, ""))


def compute_content_hash(source: str, title: str, url: str | None = None) -> str:
    """Строит детерминированный SHA-256 отпечаток новости для защиты от дублей.

    Стратегия: при наличии ссылки опираемся на канонический URL без UTM-меток (устойчив к
    редакторским правкам заголовка), для постов Telegram без ссылки — на связку источник+заголовок.
    """
    canonical_url = normalize_url(url or "")
    if canonical_url:
        normalized = f"url:{canonical_url}"
    else:
        normalized = f"src:{source.strip().lower()}|title:{title.strip().lower()}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def matches_keywords(text: str, keywords: list[str]) -> bool:
    """Фильтр вхождения хотя бы одного ключевого слова (регистронезависимый)."""
    # Пустой справочник ключевых слов означает, что фильтрация по темам отключена.
    if not keywords:
        return True
    lowered = text.lower()
    return any(kw.strip().lower() in lowered for kw in keywords if kw.strip())


def detect_language(text: str, hint_lang: str | None = None) -> str | None:
    """Определяет ISO-код языка: приоритет у метаданных RSS (hint_lang), затем анализ текста."""
    if hint_lang and hint_lang.strip():
        # Приводим теги вида "ru-RU" или "en_US" к базовому двухбуквенному коду ("ru", "en").
        return hint_lang.strip().lower().split("-")[0].split("_")[0]

    # На сверхкоротких строках статистический детектор часто ошибается — возвращаем None.
    cleaned = text.strip()
    if len(cleaned) < 20:
        return None

    try:
        return detect(cleaned).lower()
    except LangDetectException:
        return None


def matches_language(
    text: str,
    allowed_languages: list[str],
    hint_lang: str | None = None,
) -> bool:
    """Проверяет соответствие языка новости списку разрешённых (до траты токенов OpenAI)."""
    if not allowed_languages:
        return True

    detected = detect_language(text, hint_lang=hint_lang)
    # Если язык определить не удалось, пропускаем новость (fail-open), чтобы не терять данные.
    if detected is None:
        return True

    allowed_set = {lang.strip().lower() for lang in allowed_languages if lang.strip()}
    return detected in allowed_set
