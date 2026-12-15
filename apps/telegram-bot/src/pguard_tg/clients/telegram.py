import asyncio

import httpx
from pydantic import SecretStr

from .common import ApiError, quiet_http_logs

ALLOWED_UPDATES = ['channel_post', 'edited_channel_post', 'message', 'edited_message', 'callback_query', 'my_chat_member']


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
            if method == 'deleteMessage' and status == 400 and data.get('description') == 'Bad Request: message to delete not found':
                raise ApiError('message_gone', status=400)
            params = data.get('parameters')
            delay = params.get('retry_after') if isinstance(params, dict) else None
            raise ApiError({401: 'invalid_bot_token', 403: 'telegram_forbidden', 409: 'polling_conflict',
                            429: 'telegram_rate_limit'}.get(status, 'telegram_error'),
                           status=status, retryable=status == 429 or status >= 500,
                           retry_after=delay if type(delay) is int and delay > 0 else 0)
        result = data.get('result')
        if method in ('answerCallbackQuery', 'deleteMessage') and result is True:
            return result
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

    async def send(self, chat_id, text, markup=None):
        fields = {'reply_markup': markup} if markup else {}
        message = await self._call('sendMessage', chat_id=chat_id, text=text, parse_mode='HTML',
                                   link_preview_options={'is_disabled': True}, protect_content=True, **fields)
        mid = message.get('message_id')
        chat = message.get('chat')
        if type(mid) is not int or not 0 < mid < 2**63 or not isinstance(chat, dict) or chat.get('id') != chat_id:
            raise ApiError('telegram_protocol')
        return mid

    async def edit(self, chat_id, mid, text, markup=None):
        await self._call('editMessageText', chat_id=chat_id, message_id=mid, text=text,
                         reply_markup=markup or {'inline_keyboard': []})

    async def answer(self, query_id):
        await self._call('answerCallbackQuery', callback_query_id=query_id)

    async def delete_comment(self, group_id, comment_id):
        if type(group_id) is not int or group_id >= 0 or type(comment_id) is not int or comment_id <= 0:
            raise ApiError('invalid_target')
        if await self._call('deleteMessage', chat_id=group_id, message_id=comment_id) is not True:
            raise ApiError('telegram_protocol')
