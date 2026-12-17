"""Per-attempt measurements, propagated into async cache computations."""
import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger('pguard.timing')
logger.setLevel(logging.INFO)
logger.addHandler(logging.StreamHandler())
logger.propagate = False
_current = ContextVar('job_timing', default=None)


@contextmanager
def attempt(job_id, number):
    fields = dict(limiter_ms=0, provider_ms=0, validation_ms=0, calls=0, throttled=0)
    token = _current.set(fields)
    try:
        yield
    finally:
        _current.reset(token)
        logger.info('pg_timing %s', json.dumps(dict(stage='worker', job=str(job_id), attempt=number, **fields)))


def record(field, value=1):
    fields = _current.get()
    if fields is not None:
        fields[field] += value


def elapsed(field, start):
    record(field, round((time.monotonic() - start) * 1000))
