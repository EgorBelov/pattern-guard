import asyncio
import sys

import psycopg

from .config import ConfigError, load_config, load_database_url
from .db.migrate import MigrationError, migrate


def main() -> int:
    try:
        match sys.argv[1:]:
            case ["check-config"]:
                load_config()
            case ["migrate"]:
                asyncio.run(migrate(load_database_url()))
            case _:
                print("ERROR invalid_command", file=sys.stderr)
                return 2
    except (ConfigError, MigrationError) as exc:
        print("ERROR", exc, file=sys.stderr)
        return 1
    except (psycopg.Error, OSError, ValueError):
        # Driver messages may include credentials, addresses and SQL fragments.
        print("ERROR migration_failed", file=sys.stderr)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
