import os
from pathlib import Path

from dotenv import load_dotenv


PROJECT_DIR = Path(__file__).resolve().parents[1]


def load_config(project_dir: Path = PROJECT_DIR) -> None:
    load_dotenv(project_dir / ".env", override=False)


def env_text(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def database_url() -> str:
    return os.environ["DATABASE_URL"]


def env_switch(name: str) -> bool:
    value = env_text(name).strip().lower() or "off"
    if value not in ("on", "off"):
        raise ValueError(f"{name} must be on or off")
    return value == "on"


def env_int(name: str, default: int | None, minimum: int, maximum: int | None = None) -> int | None:
    raw = env_text(name).strip()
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
