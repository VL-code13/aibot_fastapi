"""Вспомогательные утилиты: очистка текста, дедупликация и фильтры до вызова AI."""

import hashlib
import math
import re
from collections import Counter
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


def _tokenize_for_similarity(text: str) -> list[str]:
    """Разбивает текст на нормализованные токены для сравнения смысловой близости.

    Что и зачем делаем:
    1. Оставляем только буквы и цифры (убираем пунктуацию, эмодзи, спецсимволы),
       чтобы слова с кавычками или точками ('Python,' и 'Python') совпадали.
    2. Отбрасываем слова короче 3 символов ('в', 'на', 'и', 'to', 'in'), так как
       они не несут смысловой нагрузки и создают ложное сходство между любыми текстами.
    3. Применяем лёгкое усечение (до 6 символов) для русских слов, чтобы разные
       падежи и формы глаголов ('обновил', 'обновила', 'обновление') склеивались в один корень.
    """
    raw_tokens = re.findall(r"[a-zа-яё0-9]+", text.lower())
    normalized_tokens: list[str] = []

    for token in raw_tokens:
        if len(token) < 3:
            continue
        # Для кириллических слов длиннее 6 букв обрезаем окончание,
        # сохраняя основу слова для устойчивости к падежам и спряжениям.
        if len(token) > 6 and re.match(r"^[а-яё]+$", token):
            normalized_tokens.append(token[:6])
        else:
            normalized_tokens.append(token)

    return normalized_tokens


def compute_tfidf_cosine_similarity(candidate_text: str, existing_texts: list[str]) -> float:
    """Возвращает максимальное косинусное сходство (0.0..1.0) candidate_text с existing_texts.

    Алгоритм TF-IDF (Term Frequency - Inverse Document Frequency):
    - TF показывает, как часто слово встречается в конкретной новости.
    - IDF штрафует слова, которые есть почти во всех новостях (например, 'компания', 'новый'),
      и усиливает редкие ключевые слова (имена, бренды, номера версий, термины).
    - Косинусное сходство измеряет угол между векторами двух новостей:
      0.0 — тексты вообще не имеют общих значимых слов;
      1.0 — тексты идентичны по составу и весу слов.
    """
    if not existing_texts:
        return 0.0

    candidate_tokens = _tokenize_for_similarity(candidate_text)
    if not candidate_tokens:
        return 0.0

    # Токенизируем все существующие новости из окна дедупликации, отбрасывая пустые.
    docs_tokens = [tokens for text in existing_texts if (tokens := _tokenize_for_similarity(text))]
    if not docs_tokens:
        return 0.0

    # Объединяем все документы в единый корпус (новый текст + уже сохранённые),
    # чтобы корректно посчитать документную частоту (DF) каждого термина.
    all_docs = [candidate_tokens, *docs_tokens]
    total_docs = len(all_docs)

    # Считаем, в скольких документах корпуса встретился каждый уникальный токен.
    doc_freq: Counter[str] = Counter()
    for tokens in all_docs:
        doc_freq.update(set(tokens))

    # Предвычисляем сглаженный IDF для каждого слова: log((N + 1) / (df + 1)) + 1.
    # Сглаживание (+1) защищает от деления на ноль и обнуления веса слова.
    idf = {term: math.log((total_docs + 1) / (df + 1)) + 1.0 for term, df in doc_freq.items()}

    def _build_tfidf_vector(tokens: list[str]) -> tuple[dict[str, float], float]:
        """Строит разреженный TF-IDF вектор документа и сразу вычисляет его евклидову норму."""
        term_counts = Counter(tokens)
        doc_len = len(tokens)
        vector: dict[str, float] = {}
        norm_sq = 0.0

        for term, count in term_counts.items():
            # Нормализованная частота слова в документе (TF) * обратная частота в корпусе (IDF).
            weight = (count / doc_len) * idf[term]
            vector[term] = weight
            norm_sq += weight * weight

        return vector, math.sqrt(norm_sq)

    cand_vec, cand_norm = _build_tfidf_vector(candidate_tokens)
    if cand_norm == 0.0:
        return 0.0

    max_similarity = 0.0

    # Сравниваем вектор новой статьи с каждым вектором уже сохранённых новостей.
    for doc_tokens in docs_tokens:
        doc_vec, doc_norm = _build_tfidf_vector(doc_tokens)
        if doc_norm == 0.0:
            continue

        # Скалярное произведение разреженных векторов: суммируем произведения весов
        # только по тем словам, которые присутствуют в обоих текстах.
        dot_product = sum(
            cand_weight * doc_vec[term] for term, cand_weight in cand_vec.items() if term in doc_vec
        )
        similarity = dot_product / (cand_norm * doc_norm)
        if similarity > max_similarity:
            max_similarity = similarity

    return max_similarity


def is_semantic_duplicate(
    candidate_text: str,
    existing_texts: list[str],
    threshold: float,
) -> bool:
    """Проверяет, является ли новость смысловым дублем (пересказом) недавних публикаций."""
    # Порог >= 1.0 или <= 0.0 трактуем как явное отключение семантической проверки.
    if threshold <= 0.0 or threshold >= 1.0 or not existing_texts:
        return False

    similarity = compute_tfidf_cosine_similarity(candidate_text, existing_texts)
    return similarity >= threshold


# Жёсткий лимит длины обычного текстового сообщения в Telegram Bot API и MTProto.
TELEGRAM_MAX_MESSAGE_LENGTH = 4096


def truncate_telegram_message(text: str, max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH) -> str:
    """Аккуратно обрезает текст под лимит Telegram по границе слова или строки."""
    if len(text) <= max_length:
        return text

    # Оставляем 1 символ под знак многоточия '…'.
    limit = max_length - 1
    sliced = text[:limit]

    # Ищем ближайший перенос строки или пробел во второй половине текста,
    # чтобы не разрывать слово посередине.
    split_pos = max(sliced.rfind("\n"), sliced.rfind(" "))
    if split_pos > limit // 2:
        sliced = sliced[:split_pos]

    return sliced.rstrip() + "…"
