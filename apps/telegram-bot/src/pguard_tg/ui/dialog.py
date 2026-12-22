import re
from dataclasses import dataclass
from datetime import datetime

from ..intake.normalize import positive

DENIED = 'Недоступно. Вернитесь в меню и проверьте список доступных источников.'


def reply(text, markup=None):
    async def read_only(conn, now):
        return text, markup
    return read_only


@dataclass
class PrivatePages:
    messages: list[str]
    expires_at: datetime | None = None

    async def send(self, conn, telegram, user):
        for text in self.messages:
            mid = await telegram.send(user, text, {'inline_keyboard': [[{'text': '‹ В меню', 'callback_data': 'home'}]]})
            if self.expires_at:
                await conn.execute('''INSERT INTO private_redactions(user_id,message_id,next_at)
                                      VALUES (%s,%s,%s) ON CONFLICT DO NOTHING''', (user, mid, self.expires_at))


@dataclass(frozen=True)
class Dialog:
    user: int
    command: str
    message_id: int
    shared: dict | None = None
    callback: bool = False


def parse(update, *, rule_replies=False):
    callback = update.get('callback_query')
    raw = callback if isinstance(callback, dict) else update
    message = raw.get('message')
    if not isinstance(message, dict):
        return None
    actor = (raw if callback is not None else message).get('from')
    chat = message.get('chat')
    if (not isinstance(actor, dict) or not positive(actor.get('id')) or actor.get('is_bot')
            or not isinstance(chat, dict) or chat.get('type') != 'private' or chat.get('id') != actor['id']
            or not positive(message.get('message_id'))):
        return None
    if callback is not None:
        data = raw.get('data')
        if (not isinstance(data, str) or not data.isascii() or not 1 <= len(data) <= 64
                or not positive(message.get('date')) or 'inline_message_id' in raw or not isinstance(raw.get('id'), str)):
            return None
        return Dialog(actor['id'], data, message['message_id'], callback=True)
    if isinstance(message.get('users_shared'), dict):
        return Dialog(actor['id'], 'users_shared', message['message_id'], message['users_shared'])
    shared = message.get('chat_shared')
    if isinstance(shared, dict):
        return Dialog(actor['id'], 'shared', message['message_id'], shared)
    text = message.get('text')
    parent = message.get('reply_to_message')
    if (rule_replies and isinstance(parent, dict) and positive(parent.get('message_id'))
            and isinstance(parent.get('from'), dict)
            and parent['from'].get('is_bot') is True and isinstance(text, str) and 0 < len(text) <= 4096
            and not text.lstrip().startswith(('/start ', '/start@'))):
        return Dialog(actor['id'], 'rule_input', message['message_id'],
                      {'mid': parent['message_id'], 'bot': parent['from'].get('id'), 'text': text})
    if text == 'Отмена':
        return Dialog(actor['id'], '/cancel', message['message_id'])
    if not isinstance(text, str) or not text.startswith('/') or len(text) > 256:
        return None
    return Dialog(actor['id'], re.sub(r'^(/\w+)@\w+(?=\s|$)', r'\1', text.strip()), message['message_id'])
