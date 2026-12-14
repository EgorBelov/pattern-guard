import asyncio
import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import errors, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from pguard_tg.config import APP_DIR, read_local_env
from pguard_tg.db.migrate import MIGRATIONS, MIGRATION_LOCK, MigrationError, migrate, read_migrations
from pguard_tg.db.pool import BotAlreadyRunning, bot_lock, open_pool


def get_test_database_url() -> SecretStr:
    # Never infer the test target from the working DSN, local .env or libpq defaults.
    dsn = os.environ.get("TG_TEST_DATABASE_URL", "").strip()
    if not dsn:
        if os.environ.get("CI"):
            raise RuntimeError("missing_tg_test_database_url")
        raise unittest.SkipTest("TG_TEST_DATABASE_URL is not set")
    try:
        name = conninfo_to_dict(dsn).get("dbname")
        protected = [read_local_env().get("TG_DATABASE_URL"), os.environ.get("TG_DATABASE_URL"),
                     os.environ.get("PGUARD_TEST_DATABASE_URL"), os.environ.get("DATABASE_URL")]
        if not name or any(name == conninfo_to_dict(url).get("dbname") for url in protected if url):
            raise RuntimeError("unsafe_test_database")
    except psycopg.Error:
        raise RuntimeError("invalid_database_url") from None
    return SecretStr(dsn)


class TestSafety(unittest.TestCase):
    def test_explicit_test_database_only(self):
        with patch.dict(os.environ, {"TG_DATABASE_URL": "dbname=tgbot"}, clear=True):
            with self.assertRaises(unittest.SkipTest):
                get_test_database_url()
            os.environ["CI"] = "true"
            with self.assertRaisesRegex(RuntimeError, "missing_tg_test_database_url"):
                get_test_database_url()
            for dsn in ("postgresql://other@localhost/tgbot", "host=localhost"):
                os.environ["TG_TEST_DATABASE_URL"] = dsn
                with self.assertRaisesRegex(RuntimeError, "unsafe_test_database"):
                    get_test_database_url()

    def test_incomplete_or_duplicate_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(MigrationError):
                read_migrations(root)
            (root / "002_next.sql").write_text("SELECT 1;")
            with self.assertRaises(MigrationError):
                read_migrations(root)
            (root / "001_first.sql").write_text("SELECT 1;")
            (root / "001_duplicate.sql").write_text("SELECT 2;")
            with self.assertRaises(MigrationError):
                read_migrations(root)


class TestMigrations(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        dsn = get_test_database_url().get_secret_value()
        self.conn = await self.enterAsyncContext(await psycopg.AsyncConnection.connect(
            dsn, autocommit=True, connect_timeout=5,
        ))
        schema = "bot_test_" + uuid4().hex
        identifier = sql.Identifier(schema)
        await self.conn.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
        self.addAsyncCleanup(self.conn.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))
        await self.conn.execute(sql.SQL("SET search_path TO {}").format(identifier))
        self.url = SecretStr(make_conninfo(dsn, options=f"-csearch_path={schema}"))

    async def rows(self, query):
        return await (await self.conn.execute(query)).fetchall()

    async def test_cli_migrate_twice_without_bot_config(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(APP_DIR / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(MIGRATIONS, root / "migrations")
        env = {"PYTHONPATH": str(root / "src"), "TG_DATABASE_URL": self.url.get_secret_value()}

        async def run(expected, out, err):
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "pguard_tg", "migrate", cwd=root, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
            self.assertEqual((proc.returncode, stdout, stderr), (expected, out, err))

        for _ in range(2):
            await run(0, b"OK\n", b"")
        digest = hashlib.sha256((MIGRATIONS / "001_initial.sql").read_bytes()).hexdigest()
        self.assertEqual(await self.rows("SELECT version, sha256 FROM schema_migrations"), [(1, digest)])
        env["TG_DATABASE_URL"] = "not-a-dsn-synthetic-marker"
        await run(1, b"", b"ERROR migration_failed\n")
        del env["TG_DATABASE_URL"]
        await run(1, b"", b"ERROR missing_tg_database_url\n")

    async def test_rollback_and_checksum(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = shutil.copytree(MIGRATIONS, root / "migrations")
        await migrate(self.url, folder)
        second = folder / "002_extra.sql"
        second.write_text("CREATE TABLE extra(id int); SELECT 1 / 0;")
        with self.assertRaises(errors.DivisionByZero):
            await migrate(self.url, folder)
        self.assertEqual(await self.rows("SELECT to_regclass('extra'), version FROM schema_migrations"), [(None, 1)])
        second.write_text("CREATE TABLE extra(label text); INSERT INTO extra VALUES ('a;b');")
        await migrate(self.url, folder)
        self.assertEqual(await self.rows("SELECT label FROM extra"), [("a;b",)])
        second.write_text("SELECT 1;")
        with self.assertRaisesRegex(MigrationError, "migration_history_mismatch"):
            await migrate(self.url, folder)
        with self.assertRaisesRegex(MigrationError, "migration_history_mismatch"):
            await migrate(self.url)  # Older checkout without 002.

    async def test_unrelated_schema_is_untouched(self):
        await self.conn.execute("CREATE TABLE unrelated(id int)")
        with self.assertRaisesRegex(MigrationError, "schema_not_empty"):
            await migrate(self.url)
        self.assertEqual(await self.rows("SELECT to_regclass('schema_migrations'), to_regclass('messages')"),
                         [(None, None)])

    async def test_migration_lock(self):
        async with self.conn.transaction():
            await self.conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", MIGRATION_LOCK)
            with self.assertRaisesRegex(MigrationError, "migration_locked"):
                await migrate(self.url)
        await migrate(self.url)

    async def test_session_lock_and_pool(self):
        with self.assertRaisesRegex(MigrationError, "migration_required"):
            async with open_pool(self.url):
                self.fail("Pool must not apply migrations")
        await migrate(self.url)
        async with open_pool(self.url) as pool, bot_lock(self.url, 123) as owner:
            async with pool.connection() as conn:
                self.assertNotEqual(owner.info.backend_pid, conn.info.backend_pid)
            with self.assertRaises(BotAlreadyRunning):
                async with bot_lock(self.url, 123):
                    self.fail("Duplicate bot acquired the lock")
        async with bot_lock(self.url, 123) as owner:
            self.assertTrue(owner.autocommit)

    async def test_delivery_and_decision_constraints(self):
        await migrate(self.url)
        insert = self.conn.execute
        update = "INSERT INTO telegram_updates(bot_id, update_id, outcome) VALUES (10, 123, 'post')"
        await insert(update)
        with self.assertRaises(errors.UniqueViolation):
            await insert(update)
        await insert("INSERT INTO message_heads VALUES (-10, 42, 2)")
        await insert("""
            INSERT INTO messages(chat_id, message_id, version, event_id, kind, link_status, tg_date, expires_at)
            SELECT -10, 42, n, 'event-' || n, 'post', 'post', now(), now() + interval '1 day'
            FROM generate_series(1, 2) AS n
        """)
        submission = """
            INSERT INTO submissions(chat_id, message_id, version, status, job_id)
            VALUES (-10, 42, %s, 'completed', %s) RETURNING id
        """
        job_id = uuid4()
        submission_id, = await (await insert(submission, (1, job_id))).fetchone()
        with self.assertRaises(errors.UniqueViolation):
            await insert(submission, (2, job_id))
        with self.assertRaises(errors.UniqueViolation):
            await insert(submission, (1, uuid4()))
        with self.assertRaises(errors.CheckViolation):
            await insert("""
                INSERT INTO submissions(chat_id, message_id, version, status, payload, job_id)
                VALUES (-10, 42, 2, 'pending_submit', '{}', %s)
            """, (uuid4(),))
        case = "INSERT INTO review_cases(submission_id, status) VALUES (%s, 'open') RETURNING id"
        case_id, = await (await insert(case, (submission_id,))).fetchone()
        with self.assertRaises(errors.UniqueViolation):
            await insert(case, (submission_id,))
        await insert("INSERT INTO recipients(user_id, private_chat_id) VALUES (11, 11), (12, 12)")
        answer = "INSERT INTO case_answers(case_id, question, author_id, answer) VALUES (%s, 'reason', %s, 'other')"
        await insert(answer, (case_id, 11))
        with self.assertRaises(errors.UniqueViolation):
            await insert(answer, (case_id, 12))
