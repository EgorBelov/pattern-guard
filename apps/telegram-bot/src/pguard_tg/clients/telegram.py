import asyncio

import httpx
from pydantic import SecretStr

from .common import ApiError, quiet_http_logs

ALLOWED_UPDATES = ['channel_post', 'edited_channel_post', 'message', 'edited_message', 'callback_query']


class TelegramClient:
    def __init__(self, token: SecretStr, transport=None):
        quiet_http_logs()
        self.http = httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False)
        self._token = token

    async def close(self):
        await self.http.aclose()

    async def _call(self, method: str, **fields):
        polling = method == 'getUpdates'
        timeout = 35 if polling else 10
        url = f'https://api.telegram.org/bot{self._token.get_secret_value()}/{method}'
        try:
            async with asyncio.timeout(timeout):
                response = await self.http.post(url, json=fields, timeout=timeout)
        except (httpx.TimeoutException, TimeoutError):
            raise ApiError('telegram_timeout', retryable=True) from None
        except (httpx.HTTPError, httpx.InvalidURL):
            raise ApiError('telegram_connection', retryable=True) from None
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            data = {}
        if response.status_code != 200 or data.get('ok') is not True:
            status = response.status_code
            if status == 200 and type(data.get('error_code')) is int:
                status = data['error_code']
            params = data.get('parameters')
            delay = params.get('retry_after') if isinstance(params, dict) else None
            raise ApiError({401: 'invalid_bot_token', 403: 'telegram_forbidden', 409: 'polling_conflict',
                            429: 'telegram_rate_limit'}.get(status, 'telegram_error'),
                           status=status, retryable=status == 429 or status >= 500,
                           retry_after=delay if type(delay) is int and delay > 0 else 0)
        result = data.get('result')
        if not isinstance(result, list if polling else dict):
            raise ApiError('telegram_protocol')
        return result

    async def get_me(self):
        return await self._call('getMe')

    async def webhook(self):
        return await self._call('getWebhookInfo')

    async def get_chat(self, chat_id: int):
        return await self._call('getChat', chat_id=chat_id)

    async def member(self, chat_id: int, user_id: int):
        return await self._call('getChatMember', chat_id=chat_id, user_id=user_id)

    async def get_updates(self, offset: int | None):
        params = {} if offset is None else {'offset': offset}
        return await self._call('getUpdates', timeout=25, allowed_updates=ALLOWED_UPDATES, **params)
