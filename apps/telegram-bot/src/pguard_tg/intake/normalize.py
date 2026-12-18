from datetime import datetime, timezone

from .events import IncomingMessage, IntakeScope, MessageEvent, ProfileRef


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


def parse_update(update: dict, scope: IntakeScope) -> IncomingMessage | str:
    fields = [k for k in ('channel_post', 'edited_channel_post', 'message', 'edited_message') if k in update]
    if len(fields) != 1 or not isinstance(update[fields[0]], dict):
        return 'unsupported'
    kind = fields[0]
    raw = update[kind]
    post = kind.endswith('channel_post')
    edited = kind.startswith('edited_')
    chat = scope.chat_id
    group_type = 'group' if scope.chat_type == 'group' else 'supergroup'
    if post != (scope.role == 'channel') or not _chat(raw, chat, 'channel' if post else group_type):
        return 'other_chat'
    mid = raw.get('message_id')
    if not positive(mid):
        return 'invalid_id'
    if not positive(raw.get('date')) or raw['date'] > 253402300799:
        return 'invalid_date'
    date = datetime.fromtimestamp(raw['date'], timezone.utc)
    if raw.get('is_automatic_forward') is True:
        if scope.role != 'discussion':
            return 'invalid_root'
        origin = _origin(raw, scope.channel_id)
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
    if post and not scope.posts:
        skip = 'disabled'
    thread = parent = origin = None
    message_kind = 'post' if post else 'chat_message'
    sender = raw.get('from')
    if isinstance(sender, dict) and (sender.get('id') == scope.bot_id or
            (not post and sender.get('is_bot') is True and not raw.get('sender_chat'))):
        skip = 'bot_message'
    if not post:
        if raw.get('is_topic_message') and scope.chat_type != 'forum':
            skip = 'invalid_thread'
        if scope.chat_type == 'forum':
            thread = raw.get('message_thread_id')
            if thread is None and not raw.get('is_topic_message'):
                thread = 1  # Telegram may omit the General topic ID.
            if not positive(thread):
                thread, skip = None, 'invalid_thread'
        reply = raw.get('reply_to_message')
        if reply is not None:
            if (not isinstance(reply, dict) or not _chat(reply, chat, group_type)
                    or not positive(reply.get('message_id')) or reply['message_id'] == mid):
                skip = 'invalid_parent'
            else:
                parent = reply['message_id']
                if reply.get('is_automatic_forward') is True:
                    origin = _origin(reply, scope.channel_id)
                    if origin is None or scope.role != 'discussion':
                        skip = 'invalid_parent'
                elif thread == parent and 'forum_topic_created' in reply:
                    parent = None
        if scope.role == 'discussion':
            if reply is not None or edited:
                message_kind = 'comment'  # Candidate only; persisted ancestry decides the route.
            elif 'message_thread_id' in raw or 'external_reply' in raw or not scope.chat:
                return 'unrelated'
        elif not scope.chat:
            skip = 'disabled'
    if skip and not edited:
        return skip
    return IncomingMessage(chat, mid, message_kind, edited, date, None if skip else body, skip,
                           parent, origin, message_thread_id=thread)


def _encodable(text):
    try:
        text.encode('utf-8')
        return True
    except UnicodeEncodeError:
        return False


def build_event(message, context: list[dict], source_key) -> dict:
    version = message['intake_version_id']
    ref = ProfileRef(source_key=source_key, version_id=version) if version else None
    return MessageEvent(
        event_id=message['event_id'], message_id=f"{message['chat_id']}:{message['message_id']}",
        version=message['version'], text=message['body'], profile_id=message['intake_profile_id'], profile_ref=ref,
        context_expected=message['reply_to_message_id'] is not None, context=context,
    ).model_dump(mode='json', exclude_none=True)
