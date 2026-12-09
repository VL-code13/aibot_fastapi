"""Вспомогательные утилиты: вычисление хешей дедупликации и фильтрация текста."""

import hashlib
import re
from html import unescape

from langdetect import DetectorFactory, LangDetectException, detect

# Фиксируем seed для детерминированного определения языка
DetectorFactory.seed = 0


def detect_language(text: str, hint_lang: str | None = None) -> str | None:
    """Определяет ISO 639-1 код языка ('ru', 'en' и др.) по метаданным или тексту."""
    if hint_lang:
        normalized = hint_lang.strip().lower().split("-")[0]
        if normalized:
            return normalized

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
    """Проверяет, входит ли язык новости в список разрешённых.

    Если список allowed_languages пуст или язык не удалось определить на коротком тексте,
    возвращает True, чтобы не терять релевантные новости.
    """
    # Если список разрешённых языков пуст, фильтрация отключена — принимаем все новости
    if not allowed_languages:
        return True

    detected = detect_language(text, hint_lang=hint_lang)
    # На слишком коротких текстах (< 20 символов) статистический детектор может ошибаться,
    # поэтому при неопределённом языке пропускаем запись, чтобы не терять релевантные новости.
    if detected is None:
        return True

    allowed_set = {lang.strip().lower() for lang in allowed_languages if lang.strip()}
    return detected in allowed_set


def clean_html(raw_html: str) -> str:
    """Удаляет HTML-теги, декодирует спецсимволы и нормализует пробелы."""
    if not raw_html:
        return ""
    text = unescape(raw_html).replace("\xa0", " ")
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", text).strip()


def compute_content_hash(source: str, title: str, url: str | None = None) -> str:
    """Вычисляет SHA-256 хеш новости для защиты от дублей в БД."""
    normalized_url = (url or "").strip().lower()
    if normalized_url:
        payload = f"url:{normalized_url}"
    else:
        payload = f"src:{source.strip().lower()}|title:{title.strip().lower()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def matches_keywords(text: str, keywords: list[str]) -> bool:
    """Проверяет наличие хотя бы одного ключевого слова в тексте (регистронезависимо).

    Если список ключевых слов пуст, возвращает True (фильтр отключён).
    """
    if not keywords:
        return True
    lowered_text = text.lower()
    return any(kw.strip().lower() in lowered_text for kw in keywords if kw.strip())
