from copy import deepcopy
from datetime import timedelta
from itertools import product
from uuid import uuid4

from pguard_tg.db.delivery import jobs
from pguard_tg.db.sources import connections
from pguard_tg.intake.ingest import resolve_links_once
from support import FlowCase
from ui_support import GROUP, OWNER


class TestRoutes(FlowCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.uid = 900
        for chat, kind in [(-11, 'group'), (-12, 'supergroup'), (-13, 'forum')]:
            self.assertTrue(await connections.activate(self.conn, OWNER, None, {'id': chat}, 'tg-test', chat_type=kind))
        self.assertTrue(await connections.activate(self.conn, OWNER, {'id': -14}, None, 'tg-test'))

    def event(self, chat, mid, parent=None, *, edit=False, **fields):
        self.uid += 1
        kind = {-11: 'group', -14: 'channel'}.get(chat, 'supergroup')
        key = ('edited_' if edit else '') + ('channel_post' if kind == 'channel' else 'message')
        raw = {'chat': {'id': chat, 'type': kind}, 'message_id': mid, 'date': int(self.now.timestamp()),
               'text': f'Тест {mid}', 'from': {'id': 42}}
        if parent:
            raw['reply_to_message'] = {'message_id': parent, 'chat': raw['chat'], 'text': 'Не копировать'}
        raw.update(fields)
        return {'update_id': self.uid, key: raw}

    async def test_profile_version_sticks_to_delayed_reply(self):
        pair = await connections.source_for_chat(self.conn, GROUP)
        first, second = uuid4(), uuid4()
        self.assertTrue(await connections.change(self.conn, pair, moderate_chat=True, profile_version_id=first))
        await self.apply(self.event(GROUP, 32, 31))
        active = await connections.source_for_chat(self.conn, GROUP)
        self.assertTrue(await connections.change(self.conn, active, profile_version_id=second))
        await self.apply(self.event(GROUP, 31))
        self.assertEqual(await resolve_links_once(self.pool, self.settings, self.clock), 1)
        payloads = dict(await self.rows('SELECT message_id,payload FROM submissions'))
        self.assertTrue(payloads[32]['profile_ref']['version_id'] == str(first), 'delayed reply changed rules')
        self.assertEqual(payloads[31]['profile_ref'], {'source_key': str(pair['profile_source_key']),
                                                       'version_id': str(second)})
        current = await connections.source_for_chat(self.conn, GROUP)
        self.assertTrue(await connections.change(self.conn, current, profile_id='default'))
        await self.apply(self.event(GROUP, 33))
        self.assertNotIn('profile_ref', await self.scalar('SELECT payload FROM submissions WHERE message_id=33'))
        self.assertNotEqual(pair['profile_source_key'], (await connections.source_for_chat(self.conn, -11))['profile_source_key'])
        self.assertEqual(len(await jobs.claim(self.conn, self.now, submit=True, profiles=['other'])), 1)

    async def test_all_pair_switches(self):
        for n, (posts, comments, chat) in enumerate(product((False, True), repeat=3)):
            with self.subTest(posts=posts, comments=comments, chat=chat):
                await self.conn.execute('UPDATE connections SET moderate_posts=%s,moderate_comments=%s,moderate_chat=%s',
                                        (posts, comments, chat))
                base = 100 + 10*n
                for index, template in enumerate(self.updates[:5]):
                    event = deepcopy(template)
                    self.uid += 1
                    event['update_id'] = self.uid
                    raw = event.get('message') or event['channel_post']
                    raw['message_id'] = base + index
                    if index in (1, 3):
                        origin = raw if index == 1 else raw['reply_to_message']
                        origin['forward_origin']['message_id'] = base
                        origin['message_id'] = base + 1
                    if index == 4:
                        raw['reply_to_message']['message_id'] = base + 3
                    await self.apply(event)
                await self.apply(self.event(GROUP, base+5, base+2))
                await resolve_links_once(self.pool, self.settings, self.clock)
                result = await self.rows(f'''SELECT message_id,kind FROM messages JOIN submissions
                    USING(chat_id,message_id,version) WHERE message_id BETWEEN {base} AND {base+5}''')
                expected = [(base, 'post')] if posts else []
                if comments:
                    expected.extend([(base+3, 'comment'), (base+4, 'comment')])
                if chat:
                    expected.extend([(base+2, 'chat_message'), (base+5, 'chat_message')])
                self.assertCountEqual(result, expected, 'wrong route for pair switches')

    async def test_forum_parent_general_and_topic_start(self):
        await self.apply(self.event(-13, 10, message_thread_id=7))
        await self.apply(self.event(-13, 11, 10, message_thread_id=8))
        await self.apply(self.event(-13, 12, 10, message_thread_id=7))
        await self.apply(self.event(-13, 13))
        await self.apply(self.event(-13, 14, 13, message_thread_id=1))
        start = self.event(-13, 15, 7, message_thread_id=7)
        start['message']['reply_to_message']['forum_topic_created'] = {'name': 'Тема'}
        await self.apply(start)
        self.assertEqual(await self.apply(self.event(-13, 16, is_topic_message=True)), 'invalid_thread')
        rows = await self.rows("SELECT payload FROM submissions ORDER BY id")
        self.assertEqual([p['context_expected'] for p, in rows], [False, True, True, False, True, False])
        self.assertFalse(bool(rows[1][0]['context']), 'cross-topic context')
        self.assertEqual(rows[2][0]['context'], [{'message_id': '-13:10', 'text': 'Тест 10'}])
        self.assertEqual(rows[4][0]['context'][0]['message_id'], '-13:13')
        self.assertEqual(await self.rows('SELECT 1 FROM discussion_roots'), [])

    async def test_missing_parent_snapshot_and_isolation(self):
        await self.apply(self.event(-11, 10))
        update = self.event(-12, 11, 10)
        self.assertEqual(await self.apply(update), 'enqueued')
        self.assertEqual(await self.apply(update), 'duplicate')
        await self.apply(self.event(-12, 10))
        await self.apply(self.event(-12, 12, 10))
        await self.apply(self.event(-12, 10, edit=True, text='Правка'))
        await self.apply(self.event(-12, 13, 10))
        await self.apply(self.event(-12, 10, edit=True, text=None))
        await self.apply(self.event(-12, 14, 10))
        rows = await self.rows('SELECT payload FROM submissions WHERE message_id>10 ORDER BY id')
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(p['context_expected'] for p, in rows))
        self.assertEqual([[c['text'] for c in p['context']] for p, in rows], [[], ['Тест 10'], ['Правка'], []])
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions WHERE status=\'superseded\''), 2)

    async def test_delayed_chat_parent_and_revocation(self):
        await self.conn.execute('UPDATE connections SET moderate_chat=true')
        await self.apply(self.event(GROUP, 32, 31))
        await self.apply(self.event(GROUP, 31))
        self.assertEqual(await resolve_links_once(self.pool, self.settings, self.clock), 1)
        self.assertEqual(await resolve_links_once(self.pool, self.settings, self.clock), 0)
        self.assertEqual(await self.scalar('SELECT context_snapshot FROM submissions WHERE message_id=32'),
                         [{'message_id': f'{GROUP}:31', 'text': 'Тест 31'}])
        await self.apply(self.event(GROUP, 33, 32))
        await self.apply(self.event(GROUP, 34, 30))
        await self.apply(self.event(GROUP, 30))
        await self.conn.execute('UPDATE connections SET moderate_chat=false')
        await resolve_links_once(self.pool, self.settings, self.clock)
        self.assertEqual(await self.rows('SELECT body,skip_reason FROM messages WHERE message_id=34'), [(None, 'disabled')])
        self.assertEqual(await jobs.claim(self.conn, self.now, submit=True), [])
        self.assertEqual(await self.scalar('SELECT count(*) FROM submissions'), 4)

    async def test_unproven_reply_has_no_text_under_partial_consent(self):
        for mid, comments in [(90, True), (91, False)]:
            await self.conn.execute('UPDATE connections SET moderate_comments=%s,moderate_chat=%s',
                                    (comments, not comments))
            self.assertEqual(await self.apply(self.event(GROUP, mid, 81)), 'pending_link')
        self.assertEqual(await self.scalar('SELECT count(body) FROM messages'), 0, 'retained ambiguous text')
        await self.conn.execute('UPDATE connections SET moderate_comments=true,moderate_chat=true')
        await self.apply(self.updates[1])
        await resolve_links_once(self.pool, self.settings, self.clock)
        self.assertFalse(await self.rows('SELECT 1 FROM submissions'))
        self.assertEqual(await self.rows('SELECT DISTINCT skip_reason FROM messages'), [('ambiguous_scope',)])

    async def test_edit_cannot_reclassify_comment_or_move_topic(self):
        await self.conn.execute('UPDATE connections SET moderate_chat=true')
        await self.apply(self.updates[3])
        await self.conn.execute('UPDATE connections SET moderate_comments=false')
        self.assertEqual(await self.apply(self.event(GROUP, 83, edit=True)), 'disabled')
        self.assertEqual(await self.rows('SELECT kind,root_message_id,body FROM messages WHERE version=2'),
                         [('comment', 81, None)])
        await self.apply(self.event(-13, 17, message_thread_id=5))
        self.assertEqual(await self.apply(self.event(-13, 17, edit=True, message_thread_id=6)), 'invalid_thread')
        self.assertEqual(await self.rows('SELECT DISTINCT status FROM submissions'), [('superseded',)])

    async def test_controls_expiry_and_standalone_channel(self):
        for fields, reason in [({'from': {'id': self.tg.bot_id}}, 'bot_message'),
                               ({'text': None, 'new_chat_members': []}, 'no_text'),
                               ({'is_automatic_forward': True}, 'invalid_root')]:
            self.assertEqual(await self.apply(self.event(-11, 1, **fields)), reason)
        self.assertEqual(await self.apply(self.event(-14, 2, text=None, caption='Подпись')), 'enqueued')
        self.assertEqual(await self.apply(self.event(-11, 3)), 'enqueued')
        self.now += timedelta(days=self.settings.behavior.retention_days)
        await self.apply(self.event(-11, 4, 3))
        self.assertEqual(await self.scalar('SELECT context_snapshot FROM submissions WHERE message_id=4'), [])
        await self.conn.execute("UPDATE sources SET state='paused' WHERE chat_id=-11")
        row, = await jobs.claim(self.conn, self.now, submit=True)
        self.assertEqual((row['chat_id'], row['payload']['context_expected']), (-14, False))
        self.assertEqual(await self.apply(self.event(-11, 5)), 'other_chat')
        self.assertFalse(await jobs.claim(self.conn, self.now, submit=True))
