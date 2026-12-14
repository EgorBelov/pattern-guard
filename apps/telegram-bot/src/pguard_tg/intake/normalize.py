from datetime import datetime, timezone

from ..config import Settings
from .events import IncomingMessage, MessageEvent


def positive(value):
    return type(value) is int and 0 < value < 2**63


def _chat(message, chat_id, kind):
    chat = message.get('chat')
    return (isinstance(chat, dict) and type(chat.get('id')) is int
            and chat['id'] == chat_id and chat.get('type') == kind)


def _origin(message, channel_id):
    origin = message.get('forward_origin')
    if (message.get('is_automatic_forward') is True and isinstance(origin, dict)
            and origin.get('type') == 'channel' and _chat(origin, channel_id, 'channel')
            and positive(origin.get('message_id'))):
        return origin['message_id']
    return None


def parse_update(update: dict, settings: Settings) -> IncomingMessage | str:
    fields = [k for k in ('channel_post', 'edited_channel_post', 'message', 'edited_message') if k in update]
    if len(fields) != 1 or not isinstance(update[fields[0]], dict):
        return 'unsupported'
    kind = fields[0]
    raw = update[kind]
    tg = settings.telegram
    post = kind.endswith('channel_post')
    edited = kind.startswith('edited_')
    chat = tg.channel_id if post else tg.discussion_chat_id
    if not _chat(raw, chat, 'channel' if post else 'supergroup'):
        return 'other_chat'
    mid = raw.get('message_id')
    if not positive(mid):
        return 'invalid_id'
    if not positive(raw.get('date')) or raw['date'] > 253402300799:
        return 'invalid_date'
    date = datetime.fromtimestamp(raw['date'], timezone.utc)
    if not post and raw.get('is_automatic_forward') is True:
        origin = _origin(raw, tg.channel_id)
        if origin is None:
            return 'invalid_root'
        return IncomingMessage(chat, mid, 'comment', edited, date, None, root_post=origin, automatic=True)

    skip = None
    body = raw.get('text') if raw.get('text') is not None else raw.get('caption')
    if not isinstance(body, str) or not body.strip():
        skip = 'no_text'
    elif len(body) > 4096:
        skip = 'oversize'
    elif '\x00' in body or not _encodable(body):
        skip = 'invalid_text'
    behavior = settings.behavior
    if not (behavior.moderate_channel_posts if post else behavior.moderate_comments):
        skip = 'disabled'
    parent = origin = None
    if not post:
        sender = raw.get('from')
        if isinstance(sender, dict) and (sender.get('id') == tg.bot_id or
                (sender.get('is_bot') is True and not raw.get('sender_chat'))):
            skip = 'bot_message'
        reply = raw.get('reply_to_message')
        if reply is not None:
            if (not isinstance(reply, dict) or not _chat(reply, chat, 'supergroup')
                    or not positive(reply.get('message_id')) or reply['message_id'] == mid):
                skip = 'invalid_parent'
            else:
                parent = reply['message_id']
                if reply.get('is_automatic_forward') is True:
                    origin = _origin(reply, tg.channel_id)
                    if origin is None:
                        skip = 'invalid_parent'
        elif not edited:
            return 'unrelated'
    if skip and not edited:
        return skip
    return IncomingMessage(chat, mid, 'post' if post else 'comment', edited, date,
                           None if skip else body, skip, parent, origin)


def _encodable(text):
    try:
        text.encode('utf-8')
        return True
    except UnicodeEncodeError:
        return False


def build_event(message, context: list[dict], profile_id: str) -> dict:
    return MessageEvent(
        event_id=message['event_id'], message_id=f"{message['chat_id']}:{message['message_id']}",
        version=message['version'], text=message['body'], profile_id=profile_id,
        context_expected=message['kind'] == 'comment', context=context,
    ).model_dump(mode='json')
