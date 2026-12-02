import os


def env_int(name: str, default: int | None, minimum: int, maximum: int | None = None) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    message = f"{name} must be an integer " + (
        f"between {minimum} and {maximum}" if maximum is not None else f">= {minimum}"
    )
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(message) from None
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(message)
    return value


def worker_concurrency() -> int:
    return env_int("PGUARD_WORKER_CONCURRENCY", 4, 1, 64)
