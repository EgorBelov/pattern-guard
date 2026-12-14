import hashlib
import re
from pathlib import Path

from psycopg import AsyncConnection, errors
from pydantic import SecretStr

from ..config import APP_DIR

MIGRATIONS = APP_DIR / "migrations"
# Two int4 keys use a separate namespace from the bot's bigint session lock.
MIGRATION_LOCK = (0x5447424F, 1)


class MigrationError(Exception):
    """Only fixed error codes may be shown to the operator."""


def read_migrations(directory: Path) -> list[tuple[int, str, str]]:
    migrations = []
    for number, path in enumerate(sorted(directory.glob("*.sql")), start=1):
        if not re.fullmatch(rf"{number:03d}_[a-z0-9_]+\.sql", path.name):
            raise MigrationError("invalid_migrations")
        data = path.read_bytes()
        if not data.strip():
            raise MigrationError("invalid_migrations")
        migrations.append((number, hashlib.sha256(data).hexdigest(), data.decode("utf-8")))
    if not migrations:
        raise MigrationError("invalid_migrations")
    return migrations


async def check_history(conn: AsyncConnection, migrations: list[tuple[int, str, str]]) -> int:
    cursor = await conn.execute("SELECT version, sha256 FROM schema_migrations ORDER BY version")
    applied = await cursor.fetchall()
    expected = [(number, digest) for number, digest, _ in migrations[:len(applied)]]
    if applied != expected:
        raise MigrationError("migration_history_mismatch")
    return len(applied)


async def check_schema(conn: AsyncConnection) -> None:
    migrations = read_migrations(MIGRATIONS)
    try:
        applied = await check_history(conn, migrations)
    except errors.UndefinedTable:
        raise MigrationError("migration_required") from None
    if applied != len(migrations):
        raise MigrationError("migration_required")


async def migrate(database_url: SecretStr, directory: Path = MIGRATIONS) -> None:
    migrations = read_migrations(directory)
    async with await AsyncConnection.connect(database_url.get_secret_value(), connect_timeout=5) as conn:
        async with conn.transaction():
            cursor = await conn.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", MIGRATION_LOCK)
            if not (await cursor.fetchone())[0]:
                raise MigrationError("migration_locked")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version integer PRIMARY KEY,
                    sha256 text NOT NULL,
                    applied_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            applied = await check_history(conn, migrations)
            if not applied:
                # Refuse to initialise an unrelated, already populated schema.
                cursor = await conn.execute("""
                    SELECT 1 FROM pg_catalog.pg_class
                    WHERE relnamespace = current_schema()::regnamespace
                      AND relkind IN ('r', 'p', 'v', 'm', 'f') AND relname <> 'schema_migrations'
                    LIMIT 1
                """)
                if await cursor.fetchone():
                    raise MigrationError("schema_not_empty")
            for version, digest, script in migrations[applied:]:
                await conn.execute(script)
                await conn.execute(
                    "INSERT INTO schema_migrations (version, sha256) VALUES (%s, %s)", (version, digest),
                )
