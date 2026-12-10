"""Bounded memory cache with optional nonblocking Redis persistence."""

import logging
from collections import OrderedDict
from math import ceil
from time import time

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from ubas_backend.agent_scraper.config import Settings
from ubas_backend.agent_scraper.models import CapturedOffers

logger = logging.getLogger(__name__)


class ResponseCache:
    def __init__(self, settings: Settings) -> None:
        self._ttl = settings.cache_ttl_seconds
        self._max_entries = settings.cache_max_entries
        self._max_bytes = settings.cache_max_bytes
        self._size = 0
        self._entries: OrderedDict[str, tuple[bytes, float]] = OrderedDict()
        url = settings.redis_url
        self._client: Redis | None = (
            Redis.from_url(
                url.get_secret_value(),
                socket_connect_timeout=1,
                socket_timeout=1,
            )
            if url is not None and url.get_secret_value()
            else None
        )

    def _remaining(self, value: CapturedOffers, now: float) -> float:
        age = now - value.fetched_at.timestamp()
        return self._ttl - age if age >= 0 else 0

    def _remove(self, key: str) -> None:
        payload, _ = self._entries.pop(key)
        self._size -= len(payload)

    def _expire(self, now: float) -> None:
        for key in [
            key for key, (_, deadline) in self._entries.items() if deadline <= now
        ]:
            self._remove(key)

    def _remember(self, key: str, payload: bytes, deadline: float) -> None:
        if key in self._entries:
            self._remove(key)
        if len(payload) > self._max_bytes:
            return
        while (
            len(self._entries) >= self._max_entries
            or self._size + len(payload) > self._max_bytes
        ):
            self._remove(next(iter(self._entries)))
        self._entries[key] = (payload, deadline)
        self._size += len(payload)

    async def get(self, key: str) -> CapturedOffers | None:
        now = time()
        self._expire(now)
        entry = self._entries.get(key)
        if entry is not None:
            self._entries.move_to_end(key)
            return CapturedOffers.model_validate_json(entry[0])
        if self._client is None:
            return None
        try:
            raw = await self._client.get(key)
            if raw is not None:
                value = CapturedOffers.model_validate_json(raw)
                now = time()
                remaining = self._remaining(value, now)
                if remaining > 0 and value.data.get("status") == "Ready":
                    payload = raw.encode() if isinstance(raw, str) else raw
                    self._remember(key, payload, now + remaining)
                    return value
        except RedisError, ValidationError, ValueError:
            # Never log Redis URLs/credentials or raw source responses.
            logger.warning("Agent cache read unavailable or invalid")
        return None

    async def set(self, key: str, value: CapturedOffers) -> None:
        now = time()
        self._expire(now)
        remaining = self._remaining(value, now)
        if remaining <= 0 or value.data.get("status") != "Ready":
            return
        payload = value.model_dump_json().encode()
        self._remember(key, payload, now + remaining)
        if self._client is not None:
            try:
                await self._client.set(key, payload, ex=max(1, ceil(remaining)))
            except RedisError:
                logger.warning("Agent cache write unavailable")

    async def aclose(self) -> None:
        self._entries.clear()
        self._size = 0
        if self._client is not None:
            await self._client.aclose()
