import asyncio
import json
import sys
from datetime import datetime, timezone
from uuid import UUID

import psycopg

from pguard_tg.db.sources import registration

from ..cleanup import cleanup
from ..clients.common import ApiError
from ..config import ConfigError, load_config, load_database_url
from ..db.migrate import MigrationError, check_schema, migrate
from ..db.pool import BotAlreadyRunning
from .retry import retry_job
from .runtime import check, run


async def export_audit(database_url):
    async with await psycopg.AsyncConnection.connect(database_url.get_secret_value(), connect_timeout=5) as conn:
        async with conn.cursor(name='audit_export') as cur:
            await cur.execute('''
                SELECT row_number() OVER (ORDER BY submission_id),probability::float8,sample_class,answer
                FROM audit_samples WHERE selected ORDER BY submission_id
            ''')
            async for number, probability, group, answer in cur:
                print(json.dumps(dict(example_id=number, probability=probability, sample_class=group, answer=answer)))


async def invitation(config, number=None):
    if config.settings.telegram.registration != 'invite' and number is None:
        raise ConfigError("invite_mode_required")
    async with await psycopg.AsyncConnection.connect(config.database_url.get_secret_value(), connect_timeout=5) as conn:
        await check_schema(conn)
        if number is not None:
            if not await registration.revoke(conn, number):
                raise ConfigError("invite_not_found")
            return
        identifier, token = await registration.issue(conn, datetime.now(timezone.utc))
    # Only output a credential after commit and only to the requesting terminal.
    print(f"Invite #{identifier} (24h)\n/start {token}")


def main() -> int:
    try:
        match sys.argv[1:]:
            case ["cleanup"] | ["cleanup", "--apply"]:
                print(json.dumps(asyncio.run(cleanup(load_database_url(), apply="--apply" in sys.argv))))
                return 0
            case ["export-audit"]:
                asyncio.run(export_audit(load_database_url()))
                return 0
            case ["invite"]:
                if not sys.stdout.isatty():
                    raise ConfigError("interactive_terminal_required")
                asyncio.run(invitation(load_config()))
            case ["revoke-invite", raw_id] if raw_id.isdecimal() and 0 < int(raw_id) < 2**63:
                asyncio.run(invitation(load_config(), int(raw_id)))
            case ["check-config"]:
                load_config()
            case ["migrate"]:
                asyncio.run(migrate(load_database_url()))
            case ["check"]:
                asyncio.run(check(load_config()))
            case ["retry-job", raw_id, "--expected-attempts", raw_attempts]:
                try:
                    job_id = UUID(raw_id)
                    attempts = int(raw_attempts)
                    if not raw_attempts.isdecimal() or attempts < 1:
                        raise ValueError
                except ValueError:
                    print("ERROR invalid_command", file=sys.stderr)
                    return 2
                asyncio.run(retry_job(load_config(), job_id, attempts))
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
