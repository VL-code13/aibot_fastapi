"""Хранилище состояния итеративных сессий AI-поиска источников в Redis (с fallback в память)."""

import logging
import uuid
from typing import Any

import redis.asyncio as aioredis
from pydantic import BaseModel, Field

from app.config import settings
from app.models import SourceType

logger = logging.getLogger(__name__)

# Время жизни сессии AI-поиска в Redis (1 час).
DISCOVERY_SESSION_TTL_SECONDS = 3600

# Локальный резервный словарь на случай, если в тестовом окружении Redis не запущен.
_MEMORY_FALLBACK_STORE: dict[str, str] = {}


class SourceCandidate(BaseModel):
    """Проверенный кандидат в источники новостей, предложенный нейросетью."""

    name: str = Field(..., description="Название сайта или Telegram-канала")
    type: SourceType = Field(..., description="Тип источника: site или tg")
    url: str = Field(..., description="Прямой проверенный URL RSS-ленты или @username канала")
    reason: str = Field(default="", description="Краткое обоснование соответствия запросу")
    meta: str = Field(
        default="", description="Метрика проверки (число записей RSS или подписчиков)"
    )


class DiscoverySessionState(BaseModel):
    """Полное состояние интерактивной сессии подбора источников."""

    session_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    query: str
    source_type: SourceType
    limit: int = Field(default=5, ge=1, le=15)
    profile_id: int | None = None
    candidates: list[SourceCandidate] = Field(default_factory=list)
    selected_indices: list[int] = Field(default_factory=list)
    seen_urls: list[str] = Field(default_factory=list)


def _session_redis_key(session_id: str) -> str:
    """Формирует пространство имён ключей Redis для сессий подбора источников."""
    return f"aibot:discover:{session_id}"


async def save_discovery_session(
    state: DiscoverySessionState,
    redis_client: Any | None = None,
) -> None:
    """Сохраняет состояние сессии поиска в Redis с TTL 1 час."""
    key = _session_redis_key(state.session_id)
    payload = state.model_dump_json()

    if redis_client is not None:
        await redis_client.set(key, payload, ex=DISCOVERY_SESSION_TTL_SECONDS)
        return

    client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        await client.set(key, payload, ex=DISCOVERY_SESSION_TTL_SECONDS)
    except Exception as exc:
        logger.debug("Redis недоступен, сохраняем сессию %s в память: %s", state.session_id, exc)
        _MEMORY_FALLBACK_STORE[key] = payload
    finally:
        await client.aclose()


async def load_discovery_session(
    session_id: str,
    redis_client: Any | None = None,
) -> DiscoverySessionState | None:
    """Загружает состояние сессии поиска по её идентификатору."""
    key = _session_redis_key(session_id)
    raw: str | None = None

    if redis_client is not None:
        raw = await redis_client.get(key)
    else:
        client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        try:
            raw = await client.get(key)
        except Exception as exc:
            logger.debug("Redis недоступен, читаем сессию %s из памяти: %s", session_id, exc)
            raw = _MEMORY_FALLBACK_STORE.get(key)
        finally:
            await client.aclose()

    if not raw:
        return None
    return DiscoverySessionState.model_validate_json(raw)


async def delete_discovery_session(
    session_id: str,
    redis_client: Any | None = None,
) -> None:
    """Удаляет завершённую сессию поиска из хранилища."""
    key = _session_redis_key(session_id)
    _MEMORY_FALLBACK_STORE.pop(key, None)

    if redis_client is not None:
        await redis_client.delete(key)
        return

    client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        await client.delete(key)
    except Exception:
        pass
    finally:
        await client.aclose()
