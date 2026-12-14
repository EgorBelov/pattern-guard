from ..clients.common import ApiError


async def check_telegram(telegram, settings):
    tg = settings.telegram
    me = await telegram.get_me()
    if me.get('id') != tg.bot_id or me.get('is_bot') is not True:
        raise ApiError('wrong_bot')
    if (await telegram.webhook()).get('url') != '':
        raise ApiError('webhook_active')
    for chat_id, kind, other in ((tg.channel_id, 'channel', tg.discussion_chat_id),
                                 (tg.discussion_chat_id, 'supergroup', tg.channel_id)):
        chat = await telegram.get_chat(chat_id)
        if chat.get('id') != chat_id or chat.get('type') != kind or chat.get('linked_chat_id') != other:
            raise ApiError('chats_not_linked')
        member = await telegram.member(chat_id, tg.bot_id)
        if member.get('status') not in ('creator', 'administrator'):
            raise ApiError('bot_not_admin')
        if (kind == 'supergroup' and settings.behavior.deletion_enabled
                and member.get('can_delete_messages') is not True):
            raise ApiError('missing_delete_permission')


async def check_guard(guard, settings):
    status = await guard.status()
    if not status.queue_enabled:
        raise ApiError('queue_disabled')
    if not status.database_available:
        raise ApiError('database_unavailable')
    if status.workers_active < 1:
        raise ApiError('workers_unavailable')
    if settings.service.profile_id not in status.profiles:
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


async def probe(telegram, guard, settings):
    await check_telegram(telegram, settings)
    _, accepting = await check_guard(guard, settings)
    if not accepting:
        raise ApiError('queue_full')
