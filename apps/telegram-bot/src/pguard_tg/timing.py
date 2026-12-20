"""Correlate stages using internal submission IDs, never Telegram identifiers."""
import json
import logging
import time
from datetime import UTC, datetime

logger = logging.getLogger('pguard_tg.timing')
logger.setLevel(logging.INFO)
logger.addHandler(logging.StreamHandler())
logger.propagate = False


def utcnow() -> datetime:
    return datetime.now(UTC)


def emit(stage, submission, **metrics):
    if submission is None:
        return
    logger.info('pg_timing %s', json.dumps(dict(stage=stage, submission=submission, **metrics)))


def elapsed(start):
    return round((time.monotonic() - start) * 1000)


def timestamp(value):
    try:
        return round(datetime.fromisoformat(value).timestamp() * 1000)
    except (ValueError, TypeError, OverflowError, OSError):
        return None
