import logging
import os
import time
from collections import OrderedDict
from typing import Protocol

from settings import env_int
from storage.postgres import Storage


logger = logging.getLogger(__name__)


class SignalCache(Protocol):
    async def get(self, key: str) -> dict | None: ...

    async def put(self, key: str, signals_json: dict) -> None: ...


class MemorySignalCache:
    def __init__(self, size: int, ttl: int = 0) -> None:
        self.size = size
        self.ttl = ttl
        self.entries: OrderedDict[str, tuple[float, dict]] = OrderedDict()

    async def get(self, key: str) -> dict | None:
        entry = self.entries.get(key)
        if entry is None:
            return None
        created_at, signals = entry
        if self.ttl and time.monotonic() - created_at >= self.ttl:
            del self.entries[key]
            return None
        self.entries.move_to_end(key)
        return signals

    async def put(self, key: str, signals_json: dict) -> None:
        self.entries[key] = (time.monotonic(), signals_json)
        self.entries.move_to_end(key)
        if len(self.entries) > self.size:
            self.entries.popitem(last=False)


class PostgresSignalCache:
    def __init__(self, storage: Storage, ttl: int) -> None:
        self.storage = storage
        self.ttl = ttl

    async def get(self, key: str) -> dict | None:
        return await self.storage.get_cached_signals(key, self.ttl)

    async def put(self, key: str, signals_json: dict) -> None:
        await self.storage.put_cached_signals(key, signals_json)


class CacheSettings:
    def __init__(self) -> None:
        self.mode = os.environ.get("PGUARD_CACHE", "").strip() or "memory"
        if self.mode not in {"off", "memory", "postgres"}:
            raise ValueError("PGUARD_CACHE must be off, memory or postgres")
        self.size = env_int("PGUARD_CACHE_SIZE", 1000, 1)
        self.ttl = env_int("PGUARD_CACHE_TTL_SECONDS", 0, 0)

    def create(self, storage: Storage | None) -> SignalCache | None:
        if self.mode == "off":
            return None
        if self.mode == "postgres":
            if storage is not None:
                return PostgresSignalCache(storage, self.ttl)
            logger.warning("PostgreSQL signal cache unavailable. Using memory cache")
        return MemorySignalCache(self.size, self.ttl)
