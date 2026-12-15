import re

from ..app.diagnostics import inspect_pair, require_admin
from ..clients.common import ApiError
from ..db import actions, cases
from . import render
from .cards import utcnow
from .dialog import DENIED, reply


async def prepare(conn, dialog, telegram, now, settings):
    match = re.fullmatch(r'r:([1-9][0-9]{0,18}):([kaid]|c:([a-z]+))', dialog.command) if dialog.callback else None
    command = re.fullmatch(r'/case ([1-9][0-9]{0,18})', dialog.command)
    if not (match or command) or (cid := int((match or command)[1])) >= 2**63:
        return reply(DENIED)
    user, mid = dialog.user, dialog.message_id if match else None
    case = await cases.get(conn, cid, user, now, message=mid)
    if not case:
        return reply(DENIED)
    if match and match[2] == 'd':
        if not await actions.target(conn, cid, now, settings):
            return reply(DENIED)
        await inspect_pair(telegram, settings, case['channel_id'], case['chat_id'], user)
    else:
        await require_admin(telegram, case['channel_id'], user)

    async def save(conn, now):
        if match and match[3]:
            if await cases.answer(conn, cid, user, mid, match[3], now):
                return None
            return DENIED, None
        if match and match[2] != 'i':
            action = {'k': 'keep', 'a': 'acknowledge', 'd': 'delete'}[match[2]]
            if await cases.decide(conn, case, user, mid, action, now, settings=settings):
                return None
            return DENIED, None
        row = await cases.get(conn, cid, user, now, message=mid)
        if not row or not row['actionable']:
            return render.closed(row), None
        if match:
            return render.card(row, details=True)
        await cases.request_card(conn, cid, user, now)
        return None
    return save


async def execute_once(pool, telegram, guard, settings, clock=utcnow):
    async with pool.connection() as conn:
        candidate = await (await conn.execute("""SELECT case_id FROM moderation_actions WHERE status='pending'
                                                ORDER BY case_id LIMIT 1""")).fetchone()
        if not candidate:
            return 0
        cid, = candidate
        row = await actions.target(conn, cid, clock(), settings, pending=True)
    try:
        if not row:
            raise ApiError('ineligible')
        await inspect_pair(telegram, settings, row['channel_id'], row['chat_id'], row['decided_by'])
        job = await guard.get_job(row['job_id'])
        if (not job.is_current or job.message_id != f"{row['chat_id']}:{row['message_id']}"
                or job.version != row['version'] or job.status != 'completed'
                or job.verdict.schema_version not in ('5', '7', '8') or job.verdict.recommendation != 'review'):
            raise ApiError('stale_job')
    except ApiError as exc:
        async with pool.connection() as conn:
            await actions.finish(conn, cid, 'cancelled', clock(), exc.code)
        return 1
    async with pool.connection() as conn, conn.transaction():
        if not await actions.claim(conn, row, settings, clock):
            return 0
    status, error = 'success', None
    try:
        await telegram.delete_comment(row['chat_id'], row['message_id'])
    except ApiError as exc:
        error = exc.code
        status = 'gone' if error == 'message_gone' else 'failed' if 400 <= exc.status < 500 else 'unknown'
    async with pool.connection() as conn:
        await actions.finish(conn, cid, status, clock(), error)
    return 1
