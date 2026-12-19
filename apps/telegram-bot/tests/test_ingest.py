import asyncio
import json
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import httpx
import psycopg
from pguard_tg.clients.telegram import TelegramClient
from pguard_tg.db.delivery import inbox
from pguard_tg.db.sources import connections
from pguard_tg.intake.ingest import apply_update, receive_once, resolve_links_once
from pguard_tg.intake.normalize import parse_update
from support import SCENARIO, FlowCase, config, telegram_response


class TestIngest(FlowCase):
    async def test_fixture_duplicate_and_snapshot(self):
        expected = []
        for update in self.updates:
            await self.apply(update)
            if update['update_id'] in (501, 504, 505, 506):
                expected.append(self.expected[len(expected)])
                self.assertEqual(await self.scalar('SELECT payload FROM submissions ORDER BY id DESC LIMIT 1'),
                                 expected[-1])
            if update['update_id'] == 504:
                self.assertEqual(await self.apply(update), 'duplicate')
        self.assertEqual(await self.apply(self.updates[3]), 'duplicate')
        self.assertEqual(await self.scalar('SELECT count(*) FROM telegram_updates'), 6)
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions'), 4)
        self.assertEqual(await self.scalar('SELECT version FROM message_heads WHERE message_id=83'), 2)
        self.assertEqual(await self.scalar('SELECT context_snapshot FROM submissions WHERE message_id=84'),
                         self.expected[2]['context'])
        self.assertEqual(await inbox.read_offset(self.conn, self.now), SCENARIO['expected_next_offset'])
        self.assertIsNone(await inbox.read_offset(self.conn, self.now + timedelta(days=8)))
        self.assertIsNone(await self.scalar('SELECT payload FROM submissions WHERE status=\'superseded\''))

    async def test_transaction_failure_stops_batch(self):
        offsets = []

        def handler(req):
            offset = json.loads(req.content).get('offset')
            offsets.append(offset)
            return telegram_response(req, [u for u in self.updates if u['update_id'] >= (offset or 0)])

        tg = TelegramClient(config().bot_token, httpx.MockTransport(handler))
        self.addAsyncCleanup(tg.close)
        original = inbox.enqueue

        async def fail(conn, row, payload, now, expiry):
            await original(conn, row, payload, now, expiry)
            if row['message_id'] == 84:
                raise psycopg.OperationalError('synthetic')

        with patch.object(inbox, 'enqueue', fail), self.assertRaises(psycopg.OperationalError):
            await receive_once(self.pool, tg, self.settings, self.clock)
        self.assertEqual(await inbox.read_offset(self.conn, self.now), 505)
        self.assertEqual(await self.scalar('SELECT count(*) FROM messages'), 2)
        self.assertEqual(await receive_once(self.pool, tg, self.settings, self.clock), 2)
        self.assertEqual(offsets, [None, 505])
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions'), 4)

    async def test_concurrent_duplicate(self):
        async def deliver():
            async with self.pool.connection() as conn:
                return await apply_update(conn, self.settings, self.updates[3], self.now)
        self.assertCountEqual(await asyncio.gather(deliver(), deliver()), ['enqueued', 'duplicate'])
        self.assertEqual(await self.rows('SELECT version FROM messages'), [(1,)])

    async def test_late_parent_and_expiry(self):
        await self.conn.execute("UPDATE sources SET moderate_chat=true")
        update = deepcopy(self.updates[3])
        reply = update['message']['reply_to_message']
        del reply['is_automatic_forward']
        self.assertEqual(await self.apply(update), 'pending_link')
        self.assertEqual(await self.apply(self.updates[4]), 'pending_link')
        self.assertEqual(await resolve_links_once(self.pool, self.settings, self.clock), 0)
        await self.apply(self.updates[1])
        self.assertEqual(await resolve_links_once(self.pool, self.settings, self.clock), 1)
        self.assertEqual(await self.rows('SELECT version,link_status FROM messages ORDER BY message_id'),
                         [(1, 'linked'), (1, 'pending_link')])
        self.now += timedelta(minutes=10)
        await resolve_links_once(self.pool, self.settings, self.clock)
        self.assertEqual(await self.rows('SELECT link_status,body FROM messages WHERE message_id=84'),
                         [('unlinked', None)])
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions'), 1)

    async def test_edit_lost_caption(self):
        update = deepcopy(self.updates[3])
        msg = update['message']
        msg['caption'] = msg.pop('text')
        msg['from']['is_bot'] = True
        msg['sender_chat'] = msg['chat']
        self.assertEqual(await self.apply(update), 'enqueued')
        edit = deepcopy(self.updates[5])
        del edit['edited_message']['text'], edit['edited_message']['reply_to_message']
        self.assertEqual(await self.apply(edit), 'no_text')
        self.assertEqual(await self.rows('SELECT version,body,root_message_id FROM messages WHERE version=2'),
                         [(2, None, 81)])
        self.assertEqual(await self.rows('SELECT status FROM submissions'), [('superseded',)])

    async def test_conflicting_root_and_other_chat(self):
        await self.apply(self.updates[1])
        update = deepcopy(self.updates[3])
        update['message']['reply_to_message']['forward_origin']['message_id'] = 999
        self.assertEqual(await self.apply(update), 'root_conflict')
        self.assertEqual(await self.rows('SELECT post_id FROM discussion_roots'), [(42,)])
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions'), 0)
        self.assertIsNone(await self.scalar('SELECT body FROM messages'))

    async def test_normalization_boundaries(self):
        scope = await connections.scoped_settings(self.conn, self.settings, self.tg.discussion_chat_id)
        for changes, skip in [({'message_id': 0}, 'invalid_id'), ({'text': '   '}, 'no_text'),
                              ({'text': 'a\x00b'}, 'invalid_text'), ({'text': 'я'*4097}, 'oversize'),
                              ({'chat': {'id': -2, 'type': 'supergroup'}}, 'other_chat'),
                              ({'from': {'is_bot': True}}, 'bot_message')]:
            update = deepcopy(self.updates[3])
            update['message'].update(changes)
            self.assertEqual(parse_update(update, scope), skip)
        for media in ({'sticker': {'file_id': 'synthetic'}}, {'photo': [{'file_id': 'synthetic'}]}):
            update = deepcopy(self.updates[3])
            del update['message']['text']
            update['message'].update(media)
            self.assertEqual(parse_update(update, scope), 'no_text')
        manual = deepcopy(self.updates[1])
        del manual['message']['is_automatic_forward']
        self.assertEqual(await self.apply(manual), 'unrelated')
        self.assertEqual(await self.scalar('SELECT count(*) FROM discussion_roots'), 0)
        update = deepcopy(self.updates[3])
        update['message']['text'] = 'я'*4096
        self.assertEqual(await self.apply(update), 'enqueued')
        self.assertEqual(await self.scalar('SELECT length(body) FROM messages'), 4096)
