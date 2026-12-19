import re

from pguard_tg.app.diagnostics import check_delete, require_access
from pguard_tg.clients.common import ApiError
from pguard_tg.clients.contracts import REVIEW_SCHEMAS
from pguard_tg.db.review import actions, automatic, cases
from pguard_tg.ui import render
from pguard_tg.ui.dialog import DENIED, PrivatePages, reply
from pguard_tg.ui.review.cards import utcnow


async def prepare(conn, dialog, telegram, now, settings):
    match = re.fullmatch(r'r:([1-9][0-9]{0,18}):([kaidp]|c:([a-z]+)|[yx]:([a-f0-9]{24}))', dialog.command) if dialog.callback else None
    command = re.fullmatch(r'/case ([1-9][0-9]{0,18})', dialog.command)
    if not (match or command) or (cid := int((match or command)[1])) >= 2**63:
        return reply(DENIED)
    user, mid = dialog.user, dialog.message_id if match else None
    case = await cases.get(conn, cid, user, now, message=mid)
    if match and await (await conn.execute('''SELECT 1 FROM notifications WHERE case_id=%s AND moderator_id=%s
            AND in_panel''', (cid, user))).fetchone():
        return reply(DENIED)
    if not case:
        return reply(DENIED)
    if match and match[2][0] in ('d', 'p', 'y'):
        target = await actions.target(conn, cid, now, settings, user=user)
        if not target or (match[2] in ('p', 'd') and (target['kind'] == 'post') != (match[2] == 'p')):
            return reply(DENIED)
        await check_delete(telegram, settings, target, user)
    else:
        await require_access(telegram, case['channel_id'], case['chat_id'], user)

    async def save(conn, now):
        if match and match[3]:
            if await cases.answer(conn, cid, user, mid, match[3], now):
                return None
            return DENIED, None
        if match and match[2] != 'i':
            action = {'k': 'keep', 'a': 'acknowledge', 'd': 'confirm',
                      'p': 'confirm', 'y': 'delete', 'x': 'cancel'}[match[2][0]]
            if await cases.decide(conn, case, user, mid, action, now, settings=settings, token=match[4]):
                return None
            return DENIED, None
        row = await cases.get(conn, cid, user, now, message=mid)
        if not row or not row['actionable']:
            return render.closed(row), None
        if match:
            text, _ = render.card(row, details=True)
            deadline = row['expires_at']
            if row['context_snapshot'] and row['context_expires_at']:
                deadline = min(deadline, row['context_expires_at'])
            return PrivatePages([text], deadline)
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
        await check_delete(telegram, settings, row, row['decided_by'])
        job = await guard.get_job(row['job_id'])
        if (not job.is_current or job.message_id != f"{row['chat_id']}:{row['message_id']}"
                or job.version != row['version'] or job.status != 'completed'
                or job.verdict.schema_version not in REVIEW_SCHEMAS or job.verdict.recommendation != 'review'):
            raise ApiError('stale_job')
        if 'owner_id' in row:
            verdict = job.verdict.model_dump(mode='json')
            if not automatic.eligible(verdict) or verdict != row['verdict']:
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
        await telegram.delete_message(row['chat_id'], row['message_id'])
    except ApiError as exc:
        error = exc.code
        status = 'gone' if error == 'message_gone' else 'failed' if 400 <= exc.status < 500 else 'unknown'
    async with pool.connection() as conn:
        await actions.finish(conn, cid, status, clock(), error)
    return 1
