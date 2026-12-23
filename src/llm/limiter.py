import asyncio
import time
from collections import deque
from contextlib import asynccontextmanager

from .config import LLMSettings


class RequestLimiter:
    """One event loop owns all admission and feedback for a gateway."""

    def __init__(self, settings: LLMSettings):
        self.adaptive = settings.adaptive_concurrency
        self.maximum = settings.max_concurrency
        self.minimum = settings.min_concurrency if self.adaptive else self.maximum
        self.limit = settings.initial_concurrency if self.adaptive else self.maximum
        self.max_rps = settings.max_rps
        self.active = 0
        self.cooldown_until = 0.0
        self._starts: deque[float] = deque()
        self._waiters: deque[asyncio.Event] = deque()
        self._generation = 0
        self._successes = 0
        self._saturated = False
        self.increases = self.decreases = 0

    def cooldown_remaining(self) -> float:
        return max(0.0, self.cooldown_until - time.monotonic())

    def _wake(self) -> None:
        if self._waiters:
            self._waiters[0].set()

    def _delay(self, now: float) -> float:
        while self._starts and self._starts[0] <= now - 1:
            self._starts.popleft()
        ready = self.cooldown_until if self.adaptive else 0.0
        if self.max_rps and len(self._starts) >= self.max_rps:
            ready = max(ready, self._starts[0] + 1)
        return ready - now

    @asynccontextmanager
    async def slot(self):
        waiter = asyncio.Event()
        self._waiters.append(waiter)
        try:
            while True:
                waiter.clear()
                if self._waiters[0] is not waiter or self.active >= self.limit:
                    await waiter.wait()
                    continue
                now = time.monotonic()
                delay = self._delay(now)
                if delay <= 0:
                    break
                await asyncio.sleep(delay)
            if self.max_rps:
                self._starts.append(now)
            self.active += 1
        finally:
            self._waiters.remove(waiter)
            self._wake()
        try:
            yield self._generation
        finally:
            self.active -= 1
            self._wake()

    def record(self, generation: int, error: str | None, retry_after: float = 0) -> None:
        if error == "provider_http_429":
            pause = retry_after or (1.0 if self.adaptive else 0.0)
            self.cooldown_until = max(self.cooldown_until, time.monotonic() + pause)
        if not self.adaptive or generation != self._generation:
            return
        if error:
            self._successes = 0
            self._saturated = False
            if error in ("provider_http_429", "provider_timeout", "provider_connect_timeout",
                         "provider_http_408", "provider_http_504"):
                # A burst of failures from the same window should halve the limit only once.
                self._generation += 1
                new_limit = max(self.minimum, self.limit // 2)
                if new_limit < self.limit:
                    self.decreases += 1
                    self.limit = new_limit
            return
        if self.limit == self.maximum:
            return
        # The completed request released its slot immediately before recording the result.
        queued_for_slot = bool(self._waiters) and (not self.max_rps or len(self._starts) < self.max_rps)
        self._saturated |= self.active + 1 >= self.limit or queued_for_slot
        self._successes += 1
        if self._successes >= self.limit:
            if self._saturated:
                self.limit += 1
                self.increases += 1
                self._wake()
            self._successes = 0
            self._saturated = False

    def snapshot(self) -> dict:
        return dict(adaptive=self.adaptive, minimum=self.minimum, maximum=self.maximum,
                    limit=self.limit, active=self.active, waiting=len(self._waiters),
                    max_rps=self.max_rps, cooldown_seconds=round(self.cooldown_remaining(), 3),
                    increases=self.increases, decreases=self.decreases)
