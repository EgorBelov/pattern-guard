from dataclasses import dataclass
import re

from ..intake.normalize import positive

DENIED = 'Недоступно. Проверьте права или откройте /start.'


def reply(text, markup=None):
    async def read_only(conn, now):
        return text, markup
    return read_only


@dataclass(frozen=True)
class Dialog:
    user: int
    command: str
    message_id: int
    shared: dict | None = None
    callback: bool = False


def parse(update):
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
    shared = message.get('chat_shared')
    if isinstance(shared, dict):
        return Dialog(actor['id'], 'shared', message['message_id'], shared)
    text = message.get('text')
    if not isinstance(text, str) or not text.startswith('/') or len(text) > 256:
        return None
    return Dialog(actor['id'], re.sub(r'^(/\w+)@\w+(?=\s|$)', r'\1', text.strip()), message['message_id'])
