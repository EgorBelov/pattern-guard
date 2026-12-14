import asyncio
import sys

import psycopg

from ..clients.common import ApiError
from ..config import ConfigError, load_config, load_database_url
from ..db.migrate import MigrationError, migrate
from ..db.pool import BotAlreadyRunning
from .runtime import check, run


def main() -> int:
    try:
        match sys.argv[1:]:
            case ["check-config"]:
                load_config()
            case ["migrate"]:
                asyncio.run(migrate(load_database_url()))
            case ["check"]:
                asyncio.run(check(load_config()))
            case ["run"]:
                asyncio.run(run(load_config()))
            case _:
                print("ERROR invalid_command", file=sys.stderr)
                return 2
    except (ConfigError, MigrationError, BotAlreadyRunning, ApiError) as exc:
        print("ERROR", exc, file=sys.stderr)
        return 1
    except (psycopg.Error, OSError, ValueError):
        # Driver messages may include credentials, addresses and SQL fragments.
        code = "migration_failed" if sys.argv[1:] == ["migrate"] else "runtime_failed"
        print("ERROR", code, file=sys.stderr)
        return 1
    print("OK")
    return 0
