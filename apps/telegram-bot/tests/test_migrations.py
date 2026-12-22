import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from database import DatabaseCase, get_test_database_url
from pguard_tg.clients.contracts import REVIEW_SCHEMAS
from pguard_tg.config import APP_DIR
from pguard_tg.db.migrate import (
    MIGRATION_LOCK,
    MIGRATIONS,
    MigrationError,
    migrate,
    read_migrations,
)
from pguard_tg.db.pool import BotAlreadyRunning, bot_lock, open_pool
from psycopg import errors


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


class TestMigrations(DatabaseCase):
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
        expected = [(n, digest) for n, digest, _ in read_migrations(MIGRATIONS)]
        self.assertEqual(await self.rows("SELECT version, sha256 FROM schema_migrations ORDER BY version"), expected)
        env["TG_DATABASE_URL"] = "not-a-dsn-synthetic-marker"
        await run(1, b"", b"ERROR migration_failed\n")
        del env["TG_DATABASE_URL"]
        await run(1, b"", b"ERROR missing_tg_database_url\n")

    async def test_auto_upgrade_disabled(self):
        previous = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for path in MIGRATIONS.glob('*.sql'):
            if int(path.name[:3]) <= 21:
                shutil.copy(path, previous)
        await migrate(self.url, previous)
        await self.conn.execute("INSERT INTO connections(channel_id,discussion_chat_id,state) VALUES(-1,-2,'legacy')")
        await migrate(self.url)
        self.assertEqual(await self.rows('SELECT auto_chat,auto_comments,auto_posts FROM sources'), [(None, None, None)])

    async def test_scores_only_upgrade_matches_card_and_executor(self):
        previous = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for path in MIGRATIONS.glob('*.sql'):
            if int(path.name[:3]) <= 16:
                shutil.copy(path, previous)
        await migrate(self.url, previous)
        await self.conn.execute("INSERT INTO recipients(user_id,private_chat_id) VALUES(123,123)")
        await migrate(self.url)
        await migrate(self.url)
        self.assertEqual(await self.rows('SELECT user_id FROM recipients'), [(123,)])
        allowed = await self.rows("""
            SELECT code::text, decision FROM generate_series(1, 99) AS code
            CROSS JOIN (VALUES ('review'), ('allow')) AS choices(decision)
            WHERE is_actionable_review(jsonb_build_object('verdict',
                jsonb_build_object('schema_version', code::text, 'recommendation', decision)))
        """)
        self.assertCountEqual(allowed, [(schema, 'review') for schema in REVIEW_SCHEMAS])

    async def test_rollback_and_checksum(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = shutil.copytree(MIGRATIONS, root / "migrations")
        await migrate(self.url, folder)
        count = len(read_migrations(folder))
        second = folder / f"{count + 1:03}_extra.sql"
        second.write_text("CREATE TABLE extra(id int); SELECT 1 / 0;")
        with self.assertRaises(errors.DivisionByZero):
            await migrate(self.url, folder)
        self.assertEqual(await self.rows("SELECT to_regclass('extra'), version FROM schema_migrations ORDER BY version"),
                         [(None, i) for i in range(1, count + 1)])
        second.write_text("CREATE TABLE extra(label text); INSERT INTO extra VALUES ('a;b');")
        await migrate(self.url, folder)
        self.assertEqual(await self.rows("SELECT label FROM extra"), [("a;b",)])
        second.write_text("SELECT 1;")
        with self.assertRaisesRegex(MigrationError, "migration_history_mismatch"):
            await migrate(self.url, folder)
        with self.assertRaisesRegex(MigrationError, "migration_history_mismatch"):
            await migrate(self.url)

    async def test_post_switch_upgrade(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for path in sorted(MIGRATIONS.glob('*.sql'))[:4]:
            shutil.copy(path, root)
        await migrate(self.url, root)
        await self.conn.execute("""
            INSERT INTO connections(channel_id, discussion_chat_id, owner_id, moderators, profile_id,
                                    state, delete_posts, post_deleters) VALUES
                (-1,-11,1,'{1}','default','active',true,'{}'),
                (-2,-12,1,'{1,2}','default','active',true,'{1}'),
                (-3,-13,1,'{1,2}','default','active',true,'{1,2}'),
                (-4,-14,1,'{1}','default','active',false,'{}')
        """)
        await migrate(self.url)
        self.assertEqual(await self.rows('SELECT delete_posts, revision FROM connections ORDER BY channel_id DESC'),
                         [(True, 1), (False, 2), (True, 1), (False, 1)])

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
