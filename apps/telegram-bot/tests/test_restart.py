from datetime import timedelta

import httpx
import psycopg
from pguard_tg.app.runtime import clients
from pguard_tg.db.delivery import inbox, jobs
from pguard_tg.db.pool import open_pool
from pguard_tg.intake.ingest import apply_update
from pguard_tg.queue.delivery import submit_once
from support import FlowCase, config, telegram_response
from test_pipeline import LocalQueue


class TestRestart(FlowCase):
    async def test_connection_lost_before_and_after_commit(self):
        async with await psycopg.AsyncConnection.connect(self.url.get_secret_value()) as db:
            await db.execute("BEGIN")
            await apply_update(db, self.settings, self.updates[0], self.now, advance=True)
            await db.close()  # PostgreSQL rolls back both the receipt and cursor.
        self.assertIsNone(await inbox.read_offset(self.conn, self.now))
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions'), 0)
        self.assertEqual(await self.apply(self.updates[0]), 'enqueued')
        async with open_pool(self.url) as restarted, restarted.connection() as conn:
            self.assertEqual(await inbox.read_offset(conn, self.now), 502)
            self.assertEqual(await apply_update(conn, self.settings, self.updates[0], self.now, advance=True),
                             'duplicate')
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions'), 1)

    async def test_minute_offline_and_abandoned_lease(self):
        api = LocalQueue()
        api.online = False
        cfg = config()
        async with clients(cfg, httpx.MockTransport(telegram_response), httpx.MockTransport(api)) as (_, guard):
            with self.assertLogs('pguard_tg.timing', 'INFO') as logs:
                await self.apply(self.updates[0])
                await submit_once(self.pool, guard, self.clock)
                self.now += timedelta(seconds=30)
                await self.apply(self.updates[3])
                abandoned, = await jobs.claim(self.conn, self.now, submit=True)
                self.now += timedelta(seconds=30)
                await self.conn.execute("UPDATE submissions SET lease_until=now()-interval '1 second' WHERE lease_token IS NOT NULL")
                api.online = True
                async with open_pool(self.url) as restarted:
                    for _ in range(2):
                        self.assertEqual(await submit_once(restarted, guard, self.clock), 1)
                    self.assertEqual(await submit_once(restarted, guard, self.clock), 0)
                self.assertFalse(await jobs.finish(self.conn, abandoned, self.now, status='failed'))
        self.assertEqual(len(api.events), 2)
        self.assertEqual(await self.scalar("SELECT count(*) FROM submissions WHERE status='submitted'"), 2)
        self.assertEqual(await inbox.read_offset(self.conn, self.now), 505)
        for marker in (cfg.api_key.get_secret_value(), cfg.bot_token.get_secret_value(),
                       self.expected[0]['text'], self.expected[1]['text']):
            self.assertNotIn(marker, str(logs.output))
