import asyncio

from ..clients.common import ApiError
from ..db.sources import connections as db


async def accessible(conn, telegram, user):
    sources = []
    for source in await db.sources(conn, user=user):
        if source["state"] == "disconnected":
            continue
        try:
            await require_access(telegram, db.primary_id(source), source["discussion_chat_id"], user)
        except ApiError:
            continue
        sources.append(source)
    return sources


async def check_telegram(telegram, settings):
    tg = settings.telegram
    me = await telegram.get_me()
    if me.get('id') != tg.bot_id or me.get('is_bot') is not True:
        raise ApiError('wrong_bot')
    if (await telegram.webhook()).get('url') != '':
        raise ApiError('webhook_active')


async def require_admin(telegram, chat_id, user, code='not_admin'):
    member = await telegram.member(chat_id, user)
    identity = member.get('user')
    if (member.get('status') not in ('creator', 'administrator')
            or not isinstance(identity, dict) or type(identity.get('id')) is not int or identity['id'] != user):
        raise ApiError(code)
    return member


async def require_access(telegram, channel, chat, user):
    await asyncio.gather(*(require_admin(telegram, cid, user) for cid in {channel, chat} if cid is not None))


def _can_delete(member):
    return member['status'] == 'creator' or member.get('can_delete_messages') is True


async def inspect_pair(telegram, settings, channel_id, group_id=None, actor=None, *, posts=False, comments=False,
                       channel=None):
    if channel is None:
        channel = await telegram.get_chat(channel_id)
    linked = channel.get('linked_chat_id')
    if (channel.get('id') != channel_id or channel.get('type') != 'channel' or type(linked) is not int
            or not -(2**63) < linked < 0 or linked == channel_id or (group_id and linked != group_id)):
        raise ApiError('chats_not_linked')
    bot = settings.telegram.bot_id
    checks = [require_admin(telegram, channel_id, bot, 'bot_not_admin'), telegram.get_chat(linked),
              require_admin(telegram, linked, bot, 'bot_not_admin')]
    if actor is not None:
        checks.extend(require_admin(telegram, chat, actor) for chat in (channel_id, linked))
    channel_bot, group, member, *admins = await asyncio.gather(*checks)
    if group.get('id') != linked or group.get('type') != 'supergroup' or group.get('linked_chat_id') != channel_id:
        raise ApiError('chats_not_linked')
    if posts and channel_bot.get('can_delete_messages') is not True:
        raise ApiError('missing_post_permission')
    if comments and (not _can_delete(member) or (admins and not _can_delete(admins[1]))):
        raise ApiError('missing_delete_permission')
    if posts and admins and admins[0]['status'] != 'creator' and admins[0].get('can_delete_messages') is not True:
        raise ApiError('missing_post_permission')
    return channel, group


async def inspect_source(telegram, settings, cid, actor, *, pick_chat=False, expected=None,
                         posts=False, comments=False):
    if expected and expected['discussion_chat_id'] is not None:
        channel, group = await inspect_pair(telegram, settings, cid, expected['discussion_chat_id'], actor,
                                            posts=posts, comments=comments)
        return channel, group, None
    obj = await telegram.get_chat(cid)
    kind = obj.get('type')
    if type(obj.get('id')) is not int or obj['id'] != cid or kind not in (
            ('group', 'supergroup') if pick_chat else ('channel',)):
        raise ApiError('wrong_source')
    if obj.get('linked_chat_id') is not None:
        if pick_chat:
            raise ApiError('linked_group')
        if expected:
            raise ApiError('source_changed')
        channel, group = await inspect_pair(telegram, settings, cid, obj['linked_chat_id'], actor, channel=obj)
        return channel, group, None
    bot, admin = await asyncio.gather(require_admin(telegram, cid, settings.telegram.bot_id, 'bot_not_admin'),
                                      require_admin(telegram, cid, actor))
    if posts or comments:
        if not _can_delete(bot) or not _can_delete(admin):
            raise ApiError('missing_post_permission' if posts else 'missing_delete_permission')
    if not pick_chat:
        return obj, None, None
    chat_type = 'forum' if kind == 'supergroup' and obj.get('is_forum') is True else kind
    if expected and expected['chat_type'] != chat_type:
        raise ApiError('source_changed')
    return None, obj, chat_type


async def inspect_saved(telegram, settings, source, actor, **kwargs):
    return await inspect_source(telegram, settings, source['channel_id'] or source['chat_id'], actor,
                                pick_chat=source.get('source_kind') == 'chat', expected=source, **kwargs)


async def check_delete(telegram, settings, target, user):
    channel, group, _ = await inspect_saved(telegram, settings, target, user,
                                            posts=target['kind'] == 'post', comments=target['kind'] != 'post')
    return channel, group


async def check_guard(guard, status, required_profiles=()):
    if not status.queue_enabled:
        raise ApiError('queue_disabled')
    if not status.database_available:
        raise ApiError('database_unavailable')
    if status.workers_active < 1:
        raise ApiError('workers_unavailable')
    if not set(required_profiles).issubset(status.profiles):
        raise ApiError('profile_not_found')
    await guard.ready()
    caps = await guard.capabilities()
    stats = await guard.queue_stats()
    try:
        batch = caps['limits']['job_ids']
        active = stats['workers']['active']
        if type(batch) is not int or batch < 1 or type(active) is not int:
            raise ApiError('api_protocol')
    except (KeyError, TypeError):
        raise ApiError('api_protocol') from None
    if active < 1:
        raise ApiError('workers_unavailable')
    return min(50, batch, status.max_batch_size), status.accepting_messages


async def probe(telegram, guard, settings, pairs=()):
    await check_telegram(telegram, settings)
    required = {settings.service.profile_id}
    for pair in pairs:
        if pair['state'] not in ('active', 'legacy'):
            continue
        await inspect_saved(telegram, settings, pair, pair['owner_id'] or settings.telegram.owner_id,
                           posts=settings.behavior.deletion_enabled and pair['delete_posts'],
                           comments=settings.behavior.deletion_enabled and (pair['delete_comments'] or pair.get('delete_chat')))
        if pair['profile_id'] and not pair.get('profile_version_id'):
            required.add(pair['profile_id'])
    _, accepting = await check_guard(guard, await guard.status(), required)
    if not accepting:
        raise ApiError('queue_full')
