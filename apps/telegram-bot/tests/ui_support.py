import json
from copy import deepcopy
from uuid import uuid4

import httpx
from database import DatabaseCase
from pguard_tg.app.runtime import clients
from pguard_tg.db.delivery import inbox, jobs
from pguard_tg.db.migrate import migrate
from pguard_tg.db.pool import open_pool
from pguard_tg.intake.ingest import receive_once
from pguard_tg.ui.review import cards
from support import NOW, SCENARIO, config, guard_response, job

OWNER, OTHER = 111111111, 222222222
CHANNEL, GROUP = -1000000000001, -1000000000002
SECOND, SECOND_GROUP = -1000000000003, -1000000000004
LOCAL = {'schema_version': '5', 'reason': 'local_rule', 'recommendation': 'review', 'signals': None,
         'matched_rules': [{'kind': 'stop_word', 'value': 'тестмаркер'}]}


SCORES_ONLY = {
    'schema_version': '9', 'provider': 'gigachat', 'fallback': 'response_filter',
    'reason': 'moderation_signal', 'recommendation': 'review', 'matched_signals': ['spam'],
    'signals': dict(profanity=0, negative_intensity=0, spam=1, harassment=0, politics=0, identity_attack=0),
}


class UIFlow(DatabaseCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await migrate(self.url)
        await self.conn.execute("ALTER TABLE recipients ALTER COLUMN notice_mode SET DEFAULT 'each'")
        self.pool = await self.enterAsyncContext(open_pool(self.url))
        cfg = config()
        self.settings = cfg.settings
        tg = self.settings.telegram
        tg.channel_id = tg.discussion_chat_id = None
        tg.moderators = []
        tg.administrators = [OTHER]
        await inbox.bind_chats(self.conn, self.settings)
        self.now = NOW
        self.uid = 1000
        self.queue = []
        self.links = {CHANNEL: GROUP, GROUP: CHANNEL, SECOND: SECOND_GROUP, SECOND_GROUP: SECOND}
        self.revoked = set()
        self.sent, self.edits, self.methods = [], [], []
        self.private_deletes = []
        self.error = None
        self.telegram, self.guard = await self.enterAsyncContext(clients(
            cfg, httpx.MockTransport(self.transport), httpx.MockTransport(self.api)))

    def api(self, req):
        result = guard_response(req).json()
        if 'profiles' in result:
            result['profiles'].append('another')
        return httpx.Response(200, json=result)

    def transport(self, req):
        method = req.url.path.rsplit('/', 1)[-1]
        self.methods.append(method)
        data = json.loads(req.content)
        chat = data.get('chat_id')
        if method == 'deleteMessage':
            self.assertGreater(chat, 0)
            self.private_deletes.append(data)
            result = True
        elif method == 'getUpdates':
            result, self.queue = self.queue, []
        elif method == 'getChat':
            result = dict(id=chat, type='channel' if chat in (CHANNEL, SECOND, -1001112229999) else 'supergroup',
                          title=f'Название <{chat}>', linked_chat_id=self.links.get(chat))
        elif method == 'getChatMember':
            result = {'user': {'id': data['user_id']},
                      'status': 'member' if (chat, data['user_id']) in self.revoked else 'administrator'}
        elif method == 'sendMessage':
            self.assertGreater(chat, 0)
            if self.error == 'timeout':
                raise httpx.ReadTimeout('synthetic')
            if self.error:
                return httpx.Response(self.error, json={'ok': False, 'parameters': {'retry_after': 15}})
            self.sent.append(data)
            result = {'chat': {'id': chat}, 'message_id': len(self.sent)}
        elif method == 'editMessageText':
            self.edits.append(data)
            result = {'message_id': data['message_id']}
        elif method in ('answerCallbackQuery', 'setMyCommands', 'setChatMenuButton'):
            result = True
        elif method == 'editMessageReplyMarkup':
            result = {'message_id': data['message_id']}
        elif method == 'getMyDescription':
            result = {'description': 'Проверка'}
        elif method == 'getMe':
            result = {'id': self.settings.telegram.bot_id, 'is_bot': True}
        elif method == 'getWebhookInfo':
            result = {'url': ''}
        else:
            self.fail(method)
        return httpx.Response(200, json={'ok': True, 'result': result})

    def clock(self):
        return self.now

    async def scalar(self, query):
        return (await self.rows(query))[0][0]

    async def receive(self, update):
        self.uid += 1
        self.queue.append({'update_id': self.uid, **update})
        await receive_once(self.pool, self.telegram, self.settings, self.clock, guard=self.guard)

    async def say(self, text, user=OWNER, *, chat=None):
        content = {'text': text} if isinstance(text, str) else {'chat_shared': text}
        await self.receive({'message': {'chat': {'id': chat or user, 'type': 'private'}, 'from': {'id': user},
                                        'message_id': self.uid, **content}})

    async def click(self, data, user=OWNER, mid=None):
        await self.receive({'callback_query': {'id': str(self.uid), 'data': data, 'from': {'id': user},
                            'message': {'chat': {'type': 'private', 'id': user}, 'message_id': mid or len(self.sent),
                                        'date': 1}}})

    def rule_button(self, label):
        rows = self.edits[-1]['reply_markup']['inline_keyboard']
        for row in rows:
            for key in row:
                if 'url' in key:
                    continue
                self.assertLessEqual(len(key['callback_data'].encode()), 64)
                if key['text'].startswith(label):
                    return key['callback_data']
        self.fail(f'Missing editor option: {label}')

    async def begin(self, user=OWNER):
        await self.say('/start', user)
        await self.click('connect', user)
        return self.sent[-1]['reply_markup']['keyboard'][0][0]['request_chat']['request_id']

    async def connect(self, channel=CHANNEL, user=OWNER):
        token = await self.begin(user)
        await self.say({'request_id': token, 'chat_id': channel}, user)
        self.assertIn('Подтвердить', str(self.sent[-1]))
        await self.click(f'confirm:{token}', user)
        self.assertIn('Канал подключён', self.sent[-1]['text'])

    async def review(self, *, post=False, channel=CHANNEL, mid=None, verdict=LOCAL):
        update = deepcopy(SCENARIO['updates'][0 if post else 3])
        msg = update['channel_post' if post else 'message']
        if mid:
            msg['message_id'] = mid
        if post:
            msg['chat']['id'] = channel
        await self.receive({k: v for k, v in update.items() if k != 'update_id'})
        submission, = await jobs.claim(self.conn, self.now, submit=True)
        event = submission['payload']
        key = uuid4()
        await jobs.finish(self.conn, submission, self.now, status='submitted', job_id=key)
        submission, = await jobs.claim(self.conn, self.now)
        status = 'completed' if verdict else 'needs_review'
        async with self.conn.transaction():
            await jobs.finish(self.conn, submission, self.now, status=status,
                              result=job(event, key, status=status, verdict=verdict))
        return await self.scalar('SELECT max(id) FROM review_cases')

    async def notify(self):
        return await cards.notify_once(self.pool, self.telegram, self.clock)

    async def refresh(self):
        return await cards.refresh_once(self.pool, self.telegram, self.clock, settings=self.settings)
