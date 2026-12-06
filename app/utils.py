"""Вспомогательные утилиты: вычисление хешей дедупликации и фильтрация текста."""

import hashlib
import re
from html import unescape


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
