import asyncio
import logging
from collections.abc import Awaitable, Callable

from psycopg import OperationalError

from contracts.models import MessageWithContext, ScoreFields, Signals, SignalsBase

from .store import SignalCache


logger = logging.getLogger(__name__)
Prediction = SignalsBase | ScoreFields


def bind_sources(signals: SignalsBase, message: MessageWithContext) -> SignalsBase:
    signals = signals.model_copy(deep=True)
    for entry in signals.evidence:
        entry.source_id = message.message_id
    signals.verify_quotes(message)
    return signals


class SignalMemo:
    def __init__(self, store: SignalCache | None) -> None:
        self.store = store
        self.waiters: dict[asyncio.Task, int] = {}
        self.pending: dict[str, asyncio.Task[tuple[Prediction, bool]]] = {}

    async def __aenter__(self) -> "SignalMemo":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        tasks = tuple(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def get_or_compute(
        self, key: str, message: MessageWithContext, compute: Callable[[], Awaitable[Prediction]],
        *, signal_model: type[SignalsBase] = Signals,
    ) -> tuple[Prediction, bool]:
        if self.store is None:
            return await compute(), False
        task = self.pending.get(key)
        shared = task is not None
        if task is None:
            task = asyncio.create_task(self._load(key, message, compute, signal_model))
            self.pending[key] = task

            def done(finished: asyncio.Task) -> None:
                if self.pending.get(key) is finished:
                    del self.pending[key]
                if not finished.cancelled():
                    # Observe the exception even if all callers have disconnected.
                    finished.exception()

            task.add_done_callback(done)
        self.waiters[task] = self.waiters.get(task, 0) + 1
        try:
            signals, cached = await asyncio.shield(task)
        finally:
            self.waiters[task] -= 1
            if not self.waiters[task]:
                del self.waiters[task]
                # Stop retries when the last lease or HTTP caller disappears.
                if not task.done():
                    self.pending.pop(key, None)
                    task.cancel()
        if isinstance(signals, ScoreFields):
            return signals.model_copy() if shared else signals, shared
        return (bind_sources(signals, message), True) if shared else (signals, cached)

    async def _load(
        self, key: str, message: MessageWithContext, compute: Callable[[], Awaitable[Prediction]],
        signal_model: type[SignalsBase],
    ) -> tuple[Prediction, bool]:
        try:
            document = await self.store.get(key)
        except OperationalError:
            logger.warning("signal_cache_read_unavailable")
        else:
            if document is not None:
                try:
                    return bind_sources(signal_model.model_validate(document), message), True
                except ValueError:
                    logger.warning("invalid_cached_signals")

        signals = await compute()
        if isinstance(signals, ScoreFields):
            # A filtered result must never replace a future full pass.
            return signals, False
        document = signals.model_dump(mode="json")
        for evidence in document["evidence"]:
            evidence["source_id"] = "message"
        try:
            await self.store.put(key, document)
        except OperationalError:
            logger.warning("signal_cache_write_unavailable")
        return signals, False
