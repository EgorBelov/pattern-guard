import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from functools import partial

from pguard_tg import timing
from pguard_tg.app.diagnostics import check_delete, require_access
from pguard_tg.clients.common import ApiError
from pguard_tg.db.review import actions, cases
from pguard_tg.ui import render

logger = logging.getLogger(__name__)
utcnow = partial(datetime.now, UTC)


class CardPacer:
    """One bot process owns polling. Budget: three immediate cards, then one per second per chat."""

    def __init__(self):
        self.until = {}
        self.pause_until = 0.0

    def blocked(self, now):
        self.until = {user: end for user, end in self.until.items() if end > now}
        return [user for user, end in self.until.items() if end > now + 2]

    def reserve(self, user, now):
        end = max(now, self.until.get(user, now))
        if now < self.pause_until or end > now + 2:
            return False
        self.until[user] = end + 1
        return True

    def pause(self, seconds):
        self.pause_until = max(self.pause_until, time.monotonic() + max(1, seconds))

    def delay(self):
        now = time.monotonic()
        deadlines = [end - 2 for end in self.until.values() if end > now + 2]
        if self.pause_until > now:
            return min(0.5, self.pause_until - now)
        return min([0.5, *(end - now for end in deadlines)])


async def recover(conn):
    await conn.execute("UPDATE notifications SET delivery_status='unknown' WHERE delivery_status='sending'")


async def notify_once(pool, telegram, clock=utcnow, *, settings=None, checking=None, pacer=None):
    if pacer and pacer.pause_until > time.monotonic():
        return 0
    if checking is None:
        checking = set()
    async with pool.connection() as conn:
        cur = await conn.execute('''
            SELECT n.case_id,n.moderator_id,d.channel_id,d.chat_id,n.preflight_failures,d.submission_id FROM notifications n
            JOIN case_details d ON d.id=n.case_id JOIN recipients r ON r.user_id=n.moderator_id
            WHERE n.delivery_status='pending' AND n.next_at<=%s AND r.active AND d.state='active'
            AND (n.requested OR (d.notify AND r.notice_mode='each')) AND n.moderator_id=ANY(d.moderators) AND d.current_version
            AND d.expires_at>%s AND r.private_chat_id=n.notification_chat_id AND r.private_chat_id=r.user_id
            AND NOT (n.case_id=ANY(%s::bigint[])) AND NOT (n.moderator_id=ANY(%s::bigint[]))
            ORDER BY n.requested DESC,n.next_at,n.case_id LIMIT 1
        ''', (clock(), clock(), list(checking), pacer.blocked(time.monotonic()) if pacer else []))
        candidate = await cur.fetchone()
        offer = candidate and await actions.target(conn, candidate[0], clock(), settings, user=candidate[1])
    if not candidate or candidate[0] in checking:
        return 0
    if pacer and not pacer.reserve(candidate[1], time.monotonic()):
        return 0
    checking.add(candidate[0])
    try:
        return await _notify(pool, telegram, clock, settings, candidate, offer, pacer)
    finally:
        checking.remove(candidate[0])


async def _notify(pool, telegram, clock, settings, candidate, offer, pacer):
    cid, user, channel, chat, failures, submission = candidate
    started = clock()
    try:
        if offer:
            try:
                chats = await check_delete(telegram, settings, offer, user)
                source = chats[0 if chat == channel else 1]
            except ApiError as exc:
                if exc.retryable:
                    raise
                offer = None
        if not offer:
            source, _ = await asyncio.gather(telegram.get_chat(chat), require_access(telegram, channel, chat, user))
        if source.get('id') != chat:
            raise ApiError('telegram_protocol')
    except ApiError as exc:
        if pacer and exc.status == 429:
            pacer.pause(exc.retry_after)
        delay = max(exc.retry_after, 2 ** min(failures, 5) if exc.retryable else 60)
        logger.warning('card_preflight code=%s delay=%s', exc.code, delay)
        async with pool.connection() as conn:
            await conn.execute("""UPDATE notifications SET next_at=%s,first_check_at=coalesce(first_check_at,%s),
                                  preflight_failures=preflight_failures+1,last_check_error=%s
                                  WHERE case_id=%s AND moderator_id=%s AND delivery_status='pending' """,
                               (clock() + timedelta(seconds=delay), started, exc.code, cid, user))
        return 1
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute('''
            UPDATE notifications n SET delivery_status='sending',first_check_at=coalesce(first_check_at,%s),
                first_send_at=coalesce(first_send_at,%s) FROM case_details d
            WHERE d.id=n.case_id AND n.case_id=%s AND n.moderator_id=%s AND n.delivery_status='pending'
              AND n.next_at<=%s AND (n.requested OR (d.notify AND EXISTS (SELECT 1 FROM recipients WHERE user_id=n.moderator_id AND notice_mode='each'))) RETURNING n.notification_chat_id
        ''', (started, clock(), cid, user, clock()))
        if not (dest := await cur.fetchone()):
            return 0
        case = await cases.get(conn, cid, user, clock())
        if not case or not case['actionable'] or dest[0] != user:
            await conn.execute("UPDATE notifications SET delivery_status='cancelled' WHERE case_id=%s AND moderator_id=%s",
                               (cid, user))
            return 1
        if offer and await actions.target(conn, cid, clock(), settings, user=user) != offer:
            offer = None
    mid, status, due = None, 'sent', clock()
    try:
        sending = time.monotonic()
        if pacer and pacer.pause_until > sending:
            raise ApiError('telegram_rate_limit', status=429, retry_after=pacer.pause_until - sending)
        mid = await telegram.send(dest[0], *render.card(case, now=clock(), username=source.get('username'), delete=bool(offer)))
    except ApiError as exc:
        if exc.status == 429:
            if pacer:
                pacer.pause(exc.retry_after)
            status, due = 'pending', clock() + timedelta(seconds=max(1, exc.retry_after))
        elif exc.status == 403:
            status = 'pending'
            async with pool.connection() as conn:
                await conn.execute('UPDATE recipients SET active=false WHERE user_id=%s', (user,))
        else:
            status = 'failed' if 400 <= exc.status < 500 else 'unknown'
    sent_at = clock() if mid else None
    if sent_at:
        timing.emit('card', submission, sent=round(sent_at.timestamp()*1000), send_ms=timing.elapsed(sending),
                    checks=failures, checking=round(started.timestamp()*1000))
    async with pool.connection() as conn:
        await conn.execute('''
            UPDATE notifications SET delivery_status=CASE WHEN needs_edit AND %s THEN 'cancelled' ELSE %s END,
                chat_message_id=%s,sent_at=%s,first_sent_at=coalesce(first_sent_at,%s),next_at=%s,delete_offered=%s,offered_revision=%s
            WHERE case_id=%s AND moderator_id=%s AND delivery_status='sending'
        ''', (status == 'pending', status, mid, sent_at, sent_at, due, bool(offer), offer and offer['revision'], cid, user))
    return 1


async def refresh_once(pool, telegram, clock=utcnow, *, settings=None):
    now = clock()
    async with pool.connection() as conn:
        cur = await conn.execute("""
            SELECT n.case_id,n.moderator_id,n.notification_chat_id,n.chat_message_id,n.confirm_token,n.confirm_until,
                   c.feedback_due>%s AND d.expires_at>%s AND d.decision IN ('keep','delete')
                   AND s.status IN ('completed','needs_review') AND q.case_id IS NULL
            FROM notifications n JOIN case_details d ON d.id=n.case_id
            JOIN review_cases c ON c.id=d.id JOIN submissions s ON s.id=c.submission_id
            LEFT JOIN moderation_actions a ON a.case_id=d.id
            LEFT JOIN case_answers q ON q.case_id=d.id AND q.question=c.decision
            WHERE n.delivery_status='sent' AND NOT n.in_panel AND (n.needs_edit OR n.confirm_until<=%s OR d.expires_at<=%s
                OR (n.asking AND (c.feedback_due IS NULL OR c.feedback_due<=%s)))
              AND (a.status IS NULL OR a.status NOT IN ('pending','sending'))
              AND n.next_at<=%s ORDER BY n.next_at LIMIT 1
        """, (now, now, now, now, now, now))
        row = await cur.fetchone()
        if not row:
            return 0
        cid, user, chat, mid, token, until, ask = row
        case = await cases.get(conn, cid, user, now)
        target = await actions.target(conn, cid, now, settings, user=user) if token else None
    delay, status, markup = 0, 'cancelled', None
    confirming = False
    try:
        if case and (case['decision'] or token):
            try:
                await require_access(telegram, case['channel_id'], case['chat_id'], user)
            except ApiError as exc:
                if exc.retryable:
                    raise
                case = None
        text = render.closed(case)
        if case and target and case['actionable']:
            await check_delete(telegram, settings, target, user)
            confirming = until > clock()
            if confirming:
                text, markup = render.confirm_delete(case, token)
            else:
                text, markup = render.card(case, now=clock(), delete=True)
            status = 'sent'
        elif case and ask:
            text += '\nУкажите причину решения:'
            markup, status = render.question(case), 'sent'
        await telegram.edit(chat, mid, text, markup)
    except ApiError as exc:
        if exc.retryable:
            delay = max(5, exc.retry_after)
            status = 'sent'
        else:
            status = 'failed'
    async with pool.connection() as conn:
        if token:
            await conn.execute("""
                UPDATE notifications n SET delivery_status=%s,next_at=%s,needs_edit=%s OR EXISTS (
                    SELECT 1 FROM case_details d WHERE d.id=n.case_id AND NOT d.current_version AND %s),
                    confirm_token=CASE WHEN %s THEN confirm_token END,
                    confirm_until=CASE WHEN %s THEN confirm_until END
                WHERE case_id=%s AND moderator_id=%s AND chat_message_id=%s AND confirm_token=%s
            """, (status, clock() + timedelta(seconds=delay), bool(delay), bool(markup),
                  bool(delay) or confirming, bool(delay) or confirming, cid, user, mid, token))
            return 1
        await conn.execute("""
            UPDATE notifications n SET asking=%s,needs_edit=%s OR (%s AND (
                EXISTS (SELECT 1 FROM case_answers WHERE case_id=n.case_id)
                OR EXISTS (SELECT 1 FROM case_details d JOIN submissions s ON s.id=d.submission_id
                           WHERE d.id=n.case_id AND s.status='superseded'))),next_at=%s,delivery_status=%s
            WHERE case_id=%s AND moderator_id=%s AND chat_message_id=%s
        """, (bool(markup) and not delay, bool(delay), bool(markup), clock() + timedelta(seconds=delay),
              status, cid, user, mid))
    return 1
