"""One digest worker per polling process. Reserve a send before talking to Telegram."""
from datetime import timedelta

from pguard_tg.app.diagnostics import require_access
from pguard_tg.clients.common import ApiError
from pguard_tg.timing import utcnow
from pguard_tg.ui.render import button, keyboard

MODES = {'digest': 'Сводка', 'quiet': 'Только по запросу', 'each': 'Каждое сообщение на проверке'}


def preferences(user, mode):
    async def save(conn, now):
        if mode in MODES:
            await conn.execute("""
                UPDATE recipients SET notice_mode=%s,digest_due=%s,digest_remind=false WHERE user_id=%s
            """, (mode, now, user))
            # Opting into individual cards must not replay old messages.
            if mode == 'each':
                await conn.execute("""UPDATE notifications SET delivery_status='cancelled'
                    WHERE moderator_id=%s AND delivery_status='pending' AND NOT requested""", (user,))
        current, = await (await conn.execute('SELECT notice_mode FROM recipients WHERE user_id=%s', (user,))).fetchone()
        rows = [[button(('✓ ' if key == current else '') + label, 'notices:' + key)] for key, label in MODES.items()]
        return ('Уведомления · для всех ваших источников\n'
                'Отдельные сообщения могут приходить часто. При 10 сообщениях за минуту включится сводка. '
                'Выключенные в источнике уведомления останутся выключенными.',
                keyboard(*rows, [button('‹ Назад', 'more'), button('В меню', 'home')]))
    return save


async def refresh_once(pool, telegram, clock=utcnow):
    now = clock()
    async with pool.connection() as conn:
        candidate = await (await conn.execute("""
            WITH due AS (
                SELECT user_id FROM recipients r WHERE active AND private_chat_id=user_id AND digest_due<=%s
                AND (digest_count>0 OR (notice_mode='digest' AND EXISTS (
                    SELECT 1 FROM notifications WHERE moderator_id=user_id AND delivery_status='pending'
                    AND NOT requested AND case_id>r.digest_seen)))
                ORDER BY digest_due,user_id LIMIT 1 FOR UPDATE SKIP LOCKED
            )
            UPDATE recipients r SET digest_due=%s FROM due WHERE r.user_id=due.user_id
            RETURNING r.user_id,notice_mode,digest_mid,digest_count,send_after<=%s,digest_high,digest_remind,digest_seen
        """, (now, now + timedelta(seconds=10), now))).fetchone()
        if not candidate:
            return 0
        user, mode, mid, old, permitted, high, remind, seen = candidate
        groups = await (await conn.execute("""
            SELECT d.primary_id,p.discussion_chat_id,count(*),max(d.id)
            FROM case_details d JOIN sources p USING(source_id)
            WHERE d.current_version AND d.notify AND d.state='active' AND d.expires_at>%s
              AND %s=ANY(d.moderators) GROUP BY d.primary_id,p.discussion_chat_id
        """, (now, user))).fetchall()
        count = latest = 0
        if mode == 'digest':
            for chat, linked, size, last in groups:
                try:
                    await require_access(telegram, chat, linked, user)
                except ApiError as exc:
                    if exc.retryable:
                        raise
                    continue
                count += size
                latest = max(latest, last)
        if latest <= seen:
            count = 0
        if not count:
            remind = False
        elif not old and not permitted:
            remind = True
        send = bool(count and permitted and (not old or remind) and latest > high)
        if count == old and not send:
            return 1
        text = f'На проверке · {count}' if count else ('Всё проверено' if not latest and mode == 'digest' else 'Сводка закрыта')
        keys = keyboard([button('Разобрать', 'digest')]) if count else None
        if send:
            # Unknown send outcomes remain reserved, including after a crash.
            result = await conn.execute("""
                UPDATE recipients SET send_after=%s,digest_high=%s,digest_count=%s,digest_mid=NULL,
                    digest_remind=false WHERE user_id=%s AND notice_mode='digest' AND digest_seen=%s
            """, (now + timedelta(minutes=15), latest, count, user, seen))
            if not result.rowcount:
                return 1
        try:
            if send:
                if mid and old:
                    await telegram.edit(user, mid, 'Сводка обновлена.')
                mid = await telegram.send(user, text, keys)
                remind = False
            elif mid:
                await telegram.edit(user, mid, text, keys)
        except ApiError as exc:
            if exc.status == 429:
                await conn.execute("""UPDATE recipients SET digest_due=%s,
                    send_after=CASE WHEN %s THEN %s ELSE send_after END,
                    digest_high=%s,digest_count=%s,digest_mid=%s,digest_remind=%s WHERE user_id=%s""",
                    (now + timedelta(seconds=max(10, exc.retry_after)), send, now, high, old, mid, remind, user))
                raise
            if exc.status == 403:
                await conn.execute('UPDATE recipients SET active=false WHERE user_id=%s', (user,))
            elif not send and exc.status == 400:
                await conn.execute('UPDATE recipients SET digest_mid=NULL,digest_count=0 WHERE user_id=%s', (user,))
            return 1
        await conn.execute("""UPDATE recipients SET digest_count=%s,digest_mid=%s,digest_remind=%s
                              WHERE user_id=%s AND digest_seen=%s""", (count, mid, remind, user, seen))
    return 1
