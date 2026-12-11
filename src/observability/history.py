"""Capture per-request network calls without copying messages or evidence."""
import logging
from dataclasses import dataclass

from psycopg import Error
from psycopg.types.json import Jsonb

from contracts.models import REGISTRY
from moderation.profile import UnknownProfile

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
        positive = [code for code in REGISTRY.codes if signals and getattr(signals, code) > 0]
        try:
            async with self.storage.pool.connection() as conn:
                await conn.execute("""
                    INSERT INTO pg_classifications(tenant_id,integration_id,source,profile_id,
                        outcome,cache_hit,local_rule,signals,calls)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, (self.tenant, self.integration, self.source, profile,
                      getattr(verdict, "recommendation", "error"), bool(getattr(verdict, "cache_hit", False)),
                      getattr(verdict, "reason", None) == "local_rule", positive, Jsonb(calls)))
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
