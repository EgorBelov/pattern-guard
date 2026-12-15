from datetime import timedelta

from psycopg import sql
from psycopg.rows import dict_row


async def pairs(conn, *, user=None, chat=None, active=False):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            SELECT * FROM connections
            WHERE (%s::bigint IS NULL OR %s=ANY(moderators))
              AND (%s::bigint IS NULL OR %s IN (channel_id,discussion_chat_id))
              AND (NOT %s OR state='active') ORDER BY channel_id
        ''', (user, user, chat, chat, active))
        return await cur.fetchall()


async def scoped_settings(conn, settings, chat):
    if type(chat) is not int or not -(2**63) < chat < 0:
        return None
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''SELECT * FROM connections WHERE %s IN (channel_id,discussion_chat_id)
                             AND state='active' FOR SHARE''', (chat,))
        pair = await cur.fetchone()
    if not pair:
        return None
    return settings.model_copy(update={
        'telegram': settings.telegram.model_copy(update={k: pair[k] for k in ('channel_id', 'discussion_chat_id')}),
        'service': settings.service.model_copy(update={'profile_id': pair['profile_id']}),
        'behavior': settings.behavior.model_copy(update={
            'moderate_channel_posts': settings.behavior.moderate_channel_posts and pair['moderate_posts'],
            'moderate_comments': settings.behavior.moderate_comments and pair['moderate_comments'],
        }),
    })


async def request(conn, user, token, now):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''SELECT * FROM connection_requests WHERE user_id=%s AND private_chat_id=%s
                             AND request_id=%s AND expires_at>%s''', (user, user, token, now))
        return await cur.fetchone()


async def begin(conn, user, token, now):
    await conn.execute('''
        INSERT INTO connection_requests(user_id,private_chat_id,request_id,expires_at) VALUES (%s,%s,%s,%s)
        ON CONFLICT (user_id) DO UPDATE SET request_id=excluded.request_id,expires_at=excluded.expires_at,
            private_chat_id=excluded.private_chat_id,channel_id=NULL,discussion_chat_id=NULL,profile_id=NULL
    ''', (user, user, token, now + timedelta(minutes=5)))


async def consume(conn, user, token, now):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''DELETE FROM connection_requests WHERE user_id=%s AND private_chat_id=%s
                             AND request_id=%s AND expires_at>%s RETURNING *''', (user, user, token, now))
        return await cur.fetchone()


async def activate(conn, user, channel, group, profile):
    # A disconnected source retains its history and may not change hands through onboarding.
    ids = [channel['id'], group['id']]
    await conn.execute('SELECT singleton FROM polling_state FOR UPDATE')
    found = await (await conn.execute('''
        SELECT channel_id,discussion_chat_id,owner_id,state FROM connections
        WHERE channel_id=ANY(%s) OR discussion_chat_id=ANY(%s) FOR UPDATE
    ''', (ids, ids))).fetchall()
    if found and found != [(*ids, user, 'disconnected')]:
        return False
    await conn.execute('''
        INSERT INTO connections(channel_id,discussion_chat_id,owner_id,moderators,profile_id,state,channel_title,group_title)
        VALUES (%s,%s,%s,%s,%s,'active',%s,%s)
        ON CONFLICT (channel_id) DO UPDATE SET state='active',revision=connections.revision+1,
            profile_id=excluded.profile_id,moderators=excluded.moderators,reviewers='{}',notify=true,
            delete_posts=false,delete_comments=false,post_deleters='{}',
            moderate_posts=true, moderate_comments=true, channel_title=excluded.channel_title,group_title=excluded.group_title
    ''', (*ids, user, [user], profile, channel.get('title', ''), group.get('title', '')))
    return True


async def change(conn, pair, **fields):
    assignments = sql.SQL(',').join(sql.SQL('{}=%s').format(sql.Identifier(k)) for k in fields)
    cur = await conn.execute(sql.SQL('''
        UPDATE connections SET {},revision=revision+1 WHERE channel_id=%s AND revision=%s
    ''').format(assignments), (*fields.values(), pair['channel_id'], pair['revision']))
    if not cur.rowcount:
        return False
    await conn.execute('''
        UPDATE notifications n SET needs_edit=true,confirm_token=NULL,confirm_until=NULL,delete_offered=false
        FROM case_details d WHERE d.id=n.case_id AND d.channel_id=%s AND d.status='open'
          AND n.delivery_status='sent' AND n.delete_offered
    ''', (pair['channel_id'],))
    if 'state' in fields or 'moderators' in fields:
        await conn.execute('''
            UPDATE notifications n SET needs_edit=true FROM case_details d
            WHERE d.id=n.case_id AND d.channel_id=%s AND n.delivery_status IN ('sent','sending')
                AND (d.state<>'active' OR NOT (n.moderator_id=ANY(d.moderators)))
        ''', (pair['channel_id'],))
    return True
