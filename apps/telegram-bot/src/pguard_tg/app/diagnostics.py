import asyncio

from ..clients.common import ApiError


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


async def inspect_pair(telegram, settings, channel_id, group_id=None, actor=None, *, posts=False, comments=False):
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
    if comments and member.get('can_delete_messages') is not True:
        raise ApiError('missing_delete_permission')
    if posts and admins and admins[0]['status'] != 'creator' and admins[0].get('can_delete_messages') is not True:
        raise ApiError('missing_post_permission')
    return channel, group


async def check_delete(telegram, settings, target, user):
    return await inspect_pair(telegram, settings, target['channel_id'], target['discussion_chat_id'], user,
                       posts=target['kind'] == 'post', comments=target['kind'] == 'comment')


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
        await inspect_pair(telegram, settings, pair['channel_id'], pair['discussion_chat_id'],
                           pair['owner_id'] or settings.telegram.owner_id,
                           posts=settings.behavior.deletion_enabled and pair['delete_posts'],
                           comments=settings.behavior.deletion_enabled and pair['delete_comments'])
        if pair['profile_id']:
            required.add(pair['profile_id'])
    _, accepting = await check_guard(guard, await guard.status(), required)
    if not accepting:
        raise ApiError('queue_full')
