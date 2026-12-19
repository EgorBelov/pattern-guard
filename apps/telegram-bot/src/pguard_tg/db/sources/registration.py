"""Admission to the source creation wizard, never an assignment of source roles."""

from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe


async def issue(conn, now):
    token = token_urlsafe(32)
    async with conn.transaction():
        await conn.execute('DELETE FROM registration_invites WHERE claimed_by IS NULL AND expires_at<=%s', (now,))
        number, = await (await conn.execute('''
            INSERT INTO registration_invites(digest,expires_at) VALUES (%s,%s) RETURNING id
        ''', (sha256(token.encode()).digest(), now + timedelta(hours=24)))).fetchone()
    return number, token


async def revoke(conn, number):
    return bool((await conn.execute('DELETE FROM registration_invites WHERE id=%s', (number,))).rowcount)


async def claim(conn, user, token, now):
    # The receipt, grant and recipient registration commit together. One
    # UPDATE arbitrates concurrent claims, including across DB connections.
    # Serialize claims by one account, including two distinct invitations.
    await conn.execute('SELECT pg_advisory_xact_lock(%s,hashint8(%s::bigint))', (0x524547, user))
    if await (await conn.execute('SELECT 1 FROM registration_invites WHERE claimed_by=%s', (user,))).fetchone():
        return True
    cur = await conn.execute('''
        UPDATE registration_invites SET digest=NULL,claimed_by=%s
        WHERE digest=%s AND expires_at>%s
    ''', (user, sha256(token.encode()).digest(), now))
    return bool(cur.rowcount)


async def allowed(conn, tg, user, *, lock=False):
    if tg.registration == 'public' or tg.configured_operator(user):
        return True
    if tg.registration != 'invite':
        return False
    query = 'SELECT 1 FROM registration_invites WHERE claimed_by=%s'
    if lock:
        query += ' FOR UPDATE'
    return bool(await (await conn.execute(query, (user,))).fetchone())
