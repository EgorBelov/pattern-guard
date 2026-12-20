"""Capture per-request network calls without copying messages or evidence."""
import logging
from dataclasses import dataclass

from psycopg import Error

from contracts.models import REGISTRY
from moderation.profile import UnknownProfile
from storage.analytics import record_classification

from .economics import current_calls


logger = logging.getLogger(__name__)


@dataclass
class History:
    storage: object
    tenant: str
    integration: str
    source: str

    async def save(self, profile, verdict, calls):
        signals = getattr(verdict, "signals", None)
        positive = [code for code in REGISTRY.codes if signals and (getattr(signals, code) or 0) > 0]
        try:
            await record_classification(
                self.storage, self.tenant, self.integration, self.source, profile,
                getattr(verdict, "recommendation", "error"), bool(getattr(verdict, "cache_hit", False)),
                getattr(verdict, "reason", None) == "local_rule", positive, calls,
            )
        except Error:
            logger.warning("analytics_write_failed")


async def observed_classification(classify, gateway, message, profiles, *, history=None, **kwargs):
    if history is None:
        return await classify(gateway, message, profiles, **kwargs)
    calls = []
    token = current_calls.set(calls)
    verdict = None
    try:
        verdict = await classify(gateway, message, profiles, **kwargs)
        return verdict
    except UnknownProfile:
        history = None
        raise
    finally:
        current_calls.reset(token)
        if history is not None:
            await history.save(message.profile_id, verdict, calls)
