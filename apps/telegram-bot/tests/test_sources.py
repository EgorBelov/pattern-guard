import asyncio
import shutil
import tempfile
from pathlib import Path

from database import DatabaseCase
from pguard_tg.db import reports
from pguard_tg.db.delivery import inbox, jobs
from pguard_tg.db.migrate import MIGRATIONS, migrate
from pguard_tg.db.sources import connections
from pguard_tg.intake.events import IncomingMessage
from pguard_tg.intake.ingest import apply_update
from psycopg import AsyncConnection, errors
from support import NOW, config

CHAT = '''
    INSERT INTO sources(source_kind,chat_id,chat_type,owner_id,moderators,profile_id,state,
                        moderate_posts,moderate_comments,moderate_chat)
    VALUES ('chat',%s,%s,1,'{1}','default','active',false,false,true)
'''
PAIR = '''
    INSERT INTO connections(channel_id,discussion_chat_id,owner_id,moderators,profile_id,state)
    VALUES (%s,%s,1,'{1}','default','active')
'''


class SourceTests(DatabaseCase):
    async def old_schema(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for path in sorted(MIGRATIONS.glob('*.sql'))[:8]:
            shutil.copy(path, folder)
        await migrate(self.url, folder)

    async def test_upgrade_preserves_work_history_roles_and_cursor(self):
        await self.old_schema()
        await self.conn.execute('''
            INSERT INTO polling_state(bot_id,next_offset) VALUES (9,81);
            INSERT INTO telegram_updates(bot_id,update_id,outcome) VALUES (9,80,'enqueued');
            INSERT INTO recipients(user_id,private_chat_id) VALUES (1,1);
            INSERT INTO connections(channel_id,discussion_chat_id,owner_id,moderators,reviewers,profile_id,
                                    state,revision,notify,moderate_posts,delete_comments,delete_posts)
                VALUES (-1,-2,1,'{1,2}','{3}','test','active',7,false,false,true,true),
                       (-3,-4,4,'{4}','{}','other','paused',2,true,true,false,false);
            INSERT INTO discussion_roots VALUES (-2,10,-1,20);
            INSERT INTO message_heads VALUES (-2,11,1),(-2,12,1),(-2,13,1);
            INSERT INTO messages(chat_id,message_id,version,event_id,kind,reply_to_message_id,
                                 root_message_id,link_status,tg_date,expires_at)
                SELECT -2,n,1,'test-'||n,'comment',10,10,'linked',now(),now()+interval '1 day'
                FROM generate_series(11,13) n;
            INSERT INTO submissions(chat_id,message_id,version,status,job_id,result)
                SELECT -2,n,1,'completed',gen_random_uuid(),
                       '{"verdict":{"schema_version":"7","recommendation":"review"}}'
                FROM generate_series(11,12) n;
            INSERT INTO submissions(chat_id,message_id,version,status,payload,attempts)
                VALUES (-2,13,1,'pending_submit','{"event_id":"test-13"}',1);
            INSERT INTO review_cases(submission_id,status) SELECT id,'open' FROM submissions WHERE message_id=11;
            INSERT INTO review_cases(submission_id,status,decision,decided_by,decided_at)
                SELECT id,'resolved','keep',1,now() FROM submissions WHERE message_id=12;
            INSERT INTO notifications(case_id,moderator_id,notification_chat_id,chat_message_id,
                                      delivery_status,offered_revision)
                SELECT id,1,1,50,'sent',7 FROM review_cases WHERE status='open';
        ''')
        tables = ['polling_state', 'telegram_updates', 'message_heads', 'messages', 'submissions',
                  'review_cases', 'notifications', 'case_details', 'moderation_targets', 'connections']
        snapshots = {}
        for table in tables:
            snapshots[table] = await self.rows(f'SELECT to_jsonb(t) FROM {table} t ORDER BY 1')
        await migrate(self.url)
        first = await self.rows('SELECT source_id,chat_id,role FROM source_chats ORDER BY chat_id')
        await migrate(self.url)
        self.assertEqual(await self.rows('SELECT source_id,chat_id,role FROM source_chats ORDER BY chat_id'), first)
        self.assertEqual(len(first), 4)
        for table, rows in snapshots.items():
            with self.subTest(table=table):
                self.assertTrue(rows)
                after = await self.rows(f'SELECT to_jsonb(t) FROM {table} t')
                self.assertCountEqual([({k: row[k] for k in rows[0][0]},) for row, in after], rows)
        self.assertEqual(await self.rows('SELECT source_kind,moderate_chat,delete_chat FROM sources'),
                         [('pair', False, False)] * 2)
        src = await connections.source_for_chat(self.conn, -2)
        self.assertEqual(src['role'], 'discussion')
        self.assertEqual(await self.rows('SELECT DISTINCT source_id FROM case_details'), [(src['source_id'],)])
        settings = config().settings
        settings.telegram.bot_id = 9
        self.assertEqual(await apply_update(self.conn, settings, {'update_id': 80}, NOW), 'duplicate')
        self.assertIsNone(await connections.scoped_settings(self.conn, settings, -4))

    async def test_ambiguous_old_binding_rolls_back(self):
        await self.old_schema()
        await self.conn.execute(PAIR, (-1, -2))
        await self.conn.execute(PAIR, (-2, -3))
        with self.assertRaises(errors.ExclusionViolation):
            await migrate(self.url)
        self.assertEqual(await self.rows('SELECT max(version) FROM schema_migrations'), [(8,)])
        self.assertEqual(await self.rows('SELECT count(*) FROM connections'), [(2,)])

    async def test_singles_do_not_enter_pair_paths(self):
        await migrate(self.url)
        await self.conn.execute(PAIR, (-10, -20))
        await self.conn.execute('''
            INSERT INTO sources(source_kind,channel_id,owner_id,moderators,profile_id,state,moderate_comments)
                VALUES ('channel',-1,1,'{1}','default','active',false);
            INSERT INTO recipients(user_id,private_chat_id) VALUES (1,1);
        ''')
        for chat, kind in [(-2, 'group'), (-3, 'supergroup'), (-4, 'forum')]:
            await self.conn.execute(CHAT, (chat, kind))
            row = await connections.source_for_chat(self.conn, chat)
            self.assertEqual((row['role'], row['chat_type'], row['channel_id']), ('chat', kind, None))
        self.assertEqual((await connections.source_for_chat(self.conn, -1))['role'], 'channel')
        pairs = await connections.pairs(self.conn, user=1)
        self.assertEqual([p['channel_id'] for p in pairs], [-10])
        self.assertEqual(await reports.scope(self.conn, 1, [-10]), ([-10, -20], False))
        for chat in (-1, -2, -3, -4):
            scope = await connections.scoped_settings(self.conn, config().settings, chat)
            self.assertEqual((scope.chat_id, scope.role), (chat, 'channel' if chat == -1 else 'chat'))
            self.assertFalse(await connections.activate(self.conn, 1, {'id': -30}, {'id': chat}, 'default'))
        for invalid in ['moderate_comments=true', 'delete_posts=true', 'channel_id=-44',
                        'chat_type=NULL', "state='legacy'", "chat_type='private'"]:
            with self.subTest(invalid=invalid), self.assertRaises(errors.CheckViolation):
                await self.conn.execute(f'UPDATE sources SET {invalid} WHERE chat_id=-2')
        with self.assertRaises(errors.CheckViolation):
            await self.conn.execute('UPDATE sources SET moderate_chat=true WHERE channel_id=-1')

    async def test_binding_reserved_across_roles_and_reactivation(self):
        await migrate(self.url)
        await self.conn.execute(PAIR, (-1, -200))
        source = await connections.source_for_chat(self.conn, -1)
        for state in ('active', 'paused', 'disconnected'):
            await self.conn.execute('UPDATE sources SET state=%s,moderate_chat=true,delete_chat=true', (state,))
            for chat in (-1, -200):
                with self.assertRaises(errors.ExclusionViolation):
                    await self.conn.execute(CHAT, (chat, 'group'))
        for statement in ['UPDATE sources SET owner_id=2,moderators=ARRAY[2]',
                          'UPDATE sources SET discussion_chat_id=-50', 'DELETE FROM sources']:
            with self.assertRaises(errors.CheckViolation):
                await self.conn.execute(statement)
        for owner in (2, 1):
            ok = await connections.activate(self.conn, owner, {'id': -1}, {'id': -200}, 'default')
            self.assertEqual(ok, owner == 1)
        self.assertEqual(await self.rows('SELECT source_id,moderate_chat,delete_chat FROM sources'),
                         [(source['source_id'], False, False)])

    async def test_competing_claims_one_chat(self):
        await migrate(self.url)
        async with await AsyncConnection.connect(self.url.get_secret_value(), autocommit=True) as other:
            async def reserve(conn, query, params):
                cur = await conn.execute(query + ' ON CONFLICT DO NOTHING', params)
                return cur.rowcount
            results = await asyncio.wait_for(asyncio.gather(
                reserve(self.conn, CHAT, (-2, 'supergroup')), reserve(other, PAIR, (-1, -2))), 5)
        self.assertCountEqual(results, [1, 0])
        self.assertEqual(await self.rows('SELECT count(*) FROM source_chats WHERE chat_id=-2'), [(1,)])

    async def test_thread_is_not_a_discussion_root(self):
        await migrate(self.url)
        await self.conn.execute(CHAT, (-3, 'forum'))
        await self.conn.execute(PAIR, (-1, -2))
        for chat, mid, thread, parent in [(-3, 5, 1, None), (-3, 6, 2, 5), (-3, 7, 1, 5), (-2, 8, None, None)]:
            message = IncomingMessage(chat, mid, 'chat_message', False, NOW, 'test', message_thread_id=thread)
            await inbox.lock_head(self.conn, chat, mid)
            row = await inbox.insert_message(self.conn, message, 1, str(mid), parent, None, None, NOW, 1)
            self.assertEqual((row['link_status'], row['root_message_id'], row['message_thread_id']),
                             ('chat', None, thread))
            self.assertEqual(bool(await inbox.context(self.conn, row, NOW)), mid == 7)
        for invalid in ["link_status='pending_link'", "kind='comment'", 'message_thread_id=0']:
            with self.assertRaises(errors.CheckViolation):
                await self.conn.execute(f'UPDATE messages SET {invalid} WHERE message_id=6')
        await self.conn.execute('''
            INSERT INTO submissions(chat_id,message_id,version,status,payload)
            SELECT chat_id,message_id,version,'pending_submit','{}' FROM messages WHERE chat_id=-2
        ''')
        self.assertEqual(await jobs.claim(self.conn, NOW.replace(year=2035), submit=True), [])
