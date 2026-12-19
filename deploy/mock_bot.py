"""Offline polling for the isolated Compose stack. Not shipped in the bot image."""

import asyncio

import httpx

from pguard_tg.app.runtime import run
from pguard_tg.config import load_config


async def respond(request):
    method = request.url.path.rsplit('/', 1)[-1]
    if method == 'getUpdates':
        await asyncio.sleep(5)
        result = []
    elif method == 'getMyDescription':
        result = {'description': ''}
    elif method == 'setMyDescription':
        result = True
    elif method == 'getMe':
        result = {'id': 333333333, 'is_bot': True}
    elif method == 'getWebhookInfo':
        result = {'url': ''}
    else:
        raise RuntimeError('unexpected mock Telegram method')
    return httpx.Response(200, json={'ok': True, 'result': result})


if __name__ == '__main__':
    asyncio.run(run(load_config(), telegram_transport=httpx.MockTransport(respond)))
