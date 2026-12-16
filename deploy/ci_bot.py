"""One synthetic post for the preconfigured CI connection, with Telegram offset semantics."""

import asyncio
import json
import time

import httpx

from mock_bot import respond
from pguard_tg.app.runtime import run
from pguard_tg.config import load_config


async def telegram(request):
    method = request.url.path.rsplit('/', 1)[-1]
    body = json.loads(request.content)
    if method == 'getChat':
        channel = body['chat_id'] == -10001
        result = dict(id=body['chat_id'], type='channel' if channel else 'supergroup',
                      linked_chat_id=-10002 if channel else -10001)
    elif method == 'getChatMember':
        result = dict(user={'id': body['user_id']}, status='administrator')
    elif method == 'getUpdates' and body.get('offset', 0) <= 42:
        result = [{'update_id': 42, 'channel_post': {'message_id': 71, 'date': int(time.time()),
                   'chat': {'id': -10001, 'type': 'channel'}, 'text': 'Синтетический пост'}}]
    else:
        return await respond(request)
    return httpx.Response(200, json={'ok': True, 'result': result})


asyncio.run(run(load_config(), telegram_transport=httpx.MockTransport(telegram)))
