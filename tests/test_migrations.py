import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from contracts.models import MessageEvent
from storage.postgres import Storage, verified_migrations


TEST_DSN = os.environ.get("PGUARD_TEST_DATABASE_URL")


class ManifestTests(unittest.TestCase):
    def test_modified_migration_is_rejected(self):
        from shutil import copyfile, copytree
        source = Path(__file__).resolve().parents[1] / "src/storage"
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("schema.sql", "migrations.sha256"):
                copyfile(source / name, root / name)
            copytree(source / "migrations", root / "migrations")
            self.assertTrue(verified_migrations(root))
            (root / "migrations/002_job_times.sql").write_text("SELECT 1;", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                verified_migrations(root)


@unittest.skipUnless(TEST_DSN, "set PGUARD_TEST_DATABASE_URL to an empty PostgreSQL database")
class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_upgrade_with_existing_job_and_concurrent_startup(self):
        schema = "test_" + uuid4().hex
        async with await psycopg.AsyncConnection.connect(TEST_DSN, autocommit=True) as conn:
            await conn.execute(f"CREATE SCHEMA {schema}")
            try:
                dsn = make_conninfo(TEST_DSN, options=f"-csearch_path={schema}")
                with patch.dict(os.environ, DATABASE_URL=dsn):
                    storage = Storage()
                try:
                    await storage.open()
                    await self.exercise_upgrade(storage)
                finally:
                    await storage.close()
            finally:
                await conn.execute(f"DROP SCHEMA {schema} CASCADE")

    async def exercise_upgrade(self, storage):
        baseline = Path(__file__).resolve().parents[1] / "src/storage/schema.sql"
        async with storage.pool.connection() as conn:
            await conn.execute(baseline.read_text(encoding="utf-8"))
        event = MessageEvent(message_id="m", event_id="e", version=1, text="Спасибо")
        old, message_id = uuid4(), uuid4()
        async with storage.pool.connection() as conn:
            await conn.execute("INSERT INTO pg_message_versions VALUES (%s,'t','i','m',1,%s)",
                               (message_id, Jsonb(event.model_dump(mode="json", exclude={"event_id"}))))
            await conn.execute("INSERT INTO pg_jobs (id,message_version_id,queue) VALUES (%s,%s,'live')",
                               (old, message_id))
        await asyncio.gather(storage.initialize(), storage.initialize())
        self.assertEqual(await storage.accept("t", "i", event), old)
        self.assertIsNone((await storage.result("t", "i", old)).created_at)
        await storage.claim(10)
        await storage.finish(old, 1, "failed", error="test")
        new = await storage.accept("t", "i", event.model_copy(update={"version": 2, "event_id": "e2"}))
        await storage.claim(10)
        await storage.finish(new, 1, "queued")
        retry = await storage.result("t", "i", new)
        self.assertIsNone(retry.finished_at)
        self.assertLessEqual(retry.created_at, retry.started_at)
        await storage.claim(10)
        await storage.finish(new, 2, "needs_review", error="invalid_model_output")
        done = await storage.result("t", "i", new)
        self.assertEqual(done.started_at, retry.started_at)
        self.assertLessEqual(retry.updated_at, done.finished_at)
        self.assertEqual(done.updated_at, done.finished_at)
