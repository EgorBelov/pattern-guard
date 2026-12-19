import json
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx
from database import DatabaseCase
from pguard_tg.config import APP_DIR, Config, Settings
from pguard_tg.db.delivery import inbox
from pguard_tg.db.migrate import migrate
from pguard_tg.db.pool import open_pool
from pguard_tg.intake.ingest import apply_update
from pydantic import SecretStr

SCENARIO = json.loads((Path(__file__).parent / 'fixtures/scenario.json').read_text(encoding='utf-8'))
NOW = datetime.fromtimestamp(1797033610, timezone.utc)


def config():
    settings = Settings.model_validate(tomllib.loads((APP_DIR / 'config.example.toml').read_text()))
    settings.service.profile_id = 'tg-test'
    settings.telegram.channel_id = -1000000000001
    settings.telegram.discussion_chat_id = -1000000000002
    settings.telegram.moderators = [111111111, 222222222]
    return Config(settings=settings, bot_token=SecretStr('123:token-marker'),
                  api_key=SecretStr('api-marker'), database_url=SecretStr('unused'))


def telegram_response(req, updates=()):
    tg = config().settings.telegram
    method = req.url.path.rsplit('/', 1)[-1]
    body = json.loads(req.content)
    if method == 'getChat':
        channel = body['chat_id'] == tg.channel_id
        result = dict(id=body['chat_id'], type='channel' if channel else 'supergroup',
                      linked_chat_id=tg.discussion_chat_id if channel else tg.channel_id)
    else:
        result = {'getMyDescription': {'description': ''}, 'setMyDescription': True, 'setMyCommands': True, 'setChatMenuButton': True, 'getMe': dict(id=tg.bot_id, is_bot=True), 'getWebhookInfo': {'url': ''},
                  'getChatMember': {'status': 'administrator', 'user': {'id': body.get('user_id')}}, 'getUpdates': list(updates)}[method]
    return httpx.Response(200, json={'ok': True, 'result': result})


def guard_response(req):
    result = {
        '/ready': {'status': 'ok'},
        '/v1/integration/status': dict(queue_enabled=True, database_available=True, accepting_messages=True,
                                       workers_active=1, profiles=['tg-test'], max_batch_size=100),
        '/v1/queue/stats': {'workers': {'active': 1}},
        '/v1/capabilities': {'limits': {'text': 4096, 'job_ids': 100}},
    }[req.url.path]
    return httpx.Response(200, json=result)


def job(event, job_id=None, status='completed', recommendation='review', **fields):
    verdict = dict(schema_version='7', recommendation=recommendation, signals={}) if status == 'completed' else None
    result = dict(job_id=str(job_id or uuid4()), message_id=event['message_id'], version=event['version'],
                  is_current=True, attempts=1, error=None, status=status, verdict=verdict)
    return {**result, **fields}


class FlowCase(DatabaseCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await migrate(self.url)
        self.pool = await self.enterAsyncContext(open_pool(self.url))
        self.settings = config().settings
        self.tg = self.settings.telegram
        await self.conn.execute("INSERT INTO connections(channel_id,discussion_chat_id,state) VALUES (%s,%s,'legacy')",
                                (self.tg.channel_id, self.tg.discussion_chat_id))
        await inbox.bind_chats(self.conn, self.settings)
        self.updates = SCENARIO['updates']
        self.expected = SCENARIO['expected_events']
        self.now = NOW

    def clock(self):
        return self.now

    async def apply(self, update):
        return await apply_update(self.conn, self.settings, update, self.now, advance=True)

    async def scalar(self, query):
        return (await self.rows(query))[0][0]
