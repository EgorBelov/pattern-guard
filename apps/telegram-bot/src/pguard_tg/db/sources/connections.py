from datetime import timedelta

from psycopg import sql
from psycopg.rows import dict_row

from pguard_tg.intake.events import IntakeScope


async def pairs(conn, *, user=None, chat=None, active=False):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            SELECT * FROM connections
            WHERE (%s::bigint IS NULL OR %s=ANY(moderators))
              AND (%s::bigint IS NULL OR %s IN (channel_id,discussion_chat_id))
              AND (NOT %s OR state='active') ORDER BY channel_id
        ''', (user, user, chat, chat, active))
        return await cur.fetchall()


async def sources(conn, *, user=None, chat=None, active=False):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("""
            SELECT * FROM sources WHERE (%s::bigint IS NULL OR %s=ANY(moderators))
              AND (%s::bigint IS NULL OR %s IN (channel_id,discussion_chat_id,chat_id))
              AND (NOT %s OR state='active') ORDER BY channel_id,chat_id
        """, (user, user, chat, chat, active))
        return await cur.fetchall()


def primary_id(source):
    return source['channel_id'] or source['chat_id']


async def source_for_chat(conn, chat):
    if type(chat) is not int or not -(2**63) < chat < 0:
        return None
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            SELECT s.*, b.role FROM source_chats b JOIN sources s USING(source_id)
            WHERE b.chat_id=%s FOR SHARE OF s
        ''', (chat,))
        return await cur.fetchone()


async def scoped_settings(conn, settings, chat):
    source = await source_for_chat(conn, chat)
    if not source or source['state'] != 'active':
        return None
    behavior = settings.behavior
    return IntakeScope(
        bot_id=settings.telegram.bot_id, chat_id=chat, channel_id=source['channel_id'],
        role=source['role'], chat_type=source['chat_type'], profile_id=source['profile_id'],
        profile_source_key=source['profile_source_key'], profile_version_id=source['profile_version_id'],
        auto_revision=source["revision"] if behavior.deletion_enabled else None,
        auto_posts=source["auto_posts"], auto_comments=source["auto_comments"], auto_chat=source["auto_chat"],
        retention_days=behavior.retention_days, chat=source['moderate_chat'],
        posts=behavior.moderate_channel_posts and source['moderate_posts'],
        comments=behavior.moderate_comments and source['moderate_comments'],
    )


async def request(conn, user, token, now):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''SELECT * FROM connection_requests WHERE user_id=%s AND private_chat_id=%s
                             AND request_id=%s AND expires_at>%s''', (user, user, token, now))
        return await cur.fetchone()


async def begin(conn, user, token, now, pick_chat=False):
    await conn.execute('''
        INSERT INTO connection_requests(user_id,private_chat_id,request_id,expires_at,pick_chat) VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (user_id) DO UPDATE SET request_id=excluded.request_id,expires_at=excluded.expires_at,
            pick_chat=excluded.pick_chat,chat_id=NULL,chat_type=NULL,
            private_chat_id=excluded.private_chat_id,channel_id=NULL,discussion_chat_id=NULL,profile_id=NULL
    ''', (user, user, token, now + timedelta(minutes=5), pick_chat))


async def consume(conn, user, token, now):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''DELETE FROM connection_requests WHERE user_id=%s AND private_chat_id=%s
                             AND request_id=%s AND expires_at>%s RETURNING *''', (user, user, token, now))
        return await cur.fetchone()


async def ask_consent(conn, source, token, now):
    await conn.execute("""
        INSERT INTO chat_consent_requests(source_id,revision,owner_id,token,expires_at) VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (source_id) DO UPDATE SET revision=excluded.revision,owner_id=excluded.owner_id,
            token=excluded.token,expires_at=excluded.expires_at
    """, (source['source_id'], source['revision'], source['owner_id'], token, now + timedelta(minutes=5)))


async def consume_consent(conn, source, token, now):
    cur = await conn.execute("""
        DELETE FROM chat_consent_requests WHERE source_id=%s AND revision=%s AND owner_id=%s
            AND token=%s AND expires_at>%s
    """, (source['source_id'], source['revision'], source['owner_id'], token, now))
    return cur.rowcount == 1


async def record_migration(conn, old, new):
    if any(type(x) is not int or not -(2**63) < x < 0 for x in (old, new)) or old == new:
        return
    await conn.execute('SELECT singleton FROM polling_state FOR UPDATE')
    await conn.execute("""
        UPDATE sources SET migrated_to=%s,state='disconnected',revision=revision+1
        WHERE chat_id=%s AND chat_type='group' AND migrated_to IS NULL
          AND NOT EXISTS (SELECT 1 FROM sources WHERE migrated_to=%s)
    """, (new, old, new))


async def activate(conn, user, channel, group, profile, *, chat_type=None):
    cid = channel['id'] if channel else None
    gid = group['id'] if group and channel else None
    chat = group['id'] if not channel else None
    kind = 'chat' if chat else 'pair' if gid else 'channel'
    ids = [x for x in (cid, gid, chat) if x is not None]
    await conn.execute('SELECT singleton FROM polling_state FOR UPDATE')
    migration = await (await conn.execute('SELECT owner_id,migrated_to FROM sources WHERE migrated_to=ANY(%s)',
                                          (ids,))).fetchone()
    if migration and (migration != (user, chat) or chat_type not in ('supergroup', 'forum')):
        return False
    found = await (await conn.execute("""
        SELECT channel_id,discussion_chat_id,chat_id,owner_id,state,migrated_to FROM sources
        WHERE source_id IN (SELECT source_id FROM source_chats WHERE chat_id=ANY(%s)) FOR UPDATE
    """, (ids,))).fetchall()
    if found and found != [(cid, gid, chat, user, 'disconnected', None)]:
        return False
    values = ([user], profile, (channel or {}).get('title', ''), (group or {}).get('title', ''),
              chat_type, bool(cid), bool(gid), bool(chat))
    if found:
        cur = await conn.execute("""
            UPDATE sources SET state='active',pause_reason=NULL,revision=revision+1,
                moderators=%s,profile_id=%s,profile_version_id=NULL,channel_title=%s,group_title=%s,reviewers='{}',notify=true,
                delete_posts=false,delete_comments=false,delete_chat=false,chat_type=%s,
                moderate_posts=%s,moderate_comments=%s,moderate_chat=%s
            WHERE coalesce(channel_id,chat_id)=%s AND owner_id=%s AND state='disconnected'
        """, (*values, cid or chat, user))
    else:
        cur = await conn.execute("""
            INSERT INTO sources(source_kind,channel_id,discussion_chat_id,chat_id,owner_id,state,
                moderators,profile_id,channel_title,group_title,chat_type,moderate_posts,moderate_comments,moderate_chat)
            VALUES (%s,%s,%s,%s,%s,'active',%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
        """, (kind, cid, gid, chat, user, *values))
    return cur.rowcount == 1


async def change(conn, pair, **fields):
    if 'profile_id' in fields:
        fields.setdefault('profile_version_id', None)
    assignments = sql.SQL(',').join(sql.SQL('{}=%s').format(sql.Identifier(k)) for k in fields)
    cur = await conn.execute(sql.SQL('''
        UPDATE sources SET {},revision=revision+1 WHERE source_id=%s AND revision=%s
    ''').format(assignments), (*fields.values(), pair['source_id'], pair['revision']))
    if not cur.rowcount:
        return False
    await conn.execute('''
        UPDATE notifications n SET needs_edit=true,confirm_token=NULL,confirm_until=NULL,delete_offered=false
        FROM case_details d WHERE d.id=n.case_id AND d.source_id=%s AND d.status='open'
          AND n.delivery_status='sent' AND n.delete_offered
    ''', (pair['source_id'],))
    if 'state' in fields or 'moderators' in fields:
        await conn.execute('''
            UPDATE notifications n SET needs_edit=true FROM case_details d
            WHERE d.id=n.case_id AND d.source_id=%s AND n.delivery_status IN ('sent','sending')
                AND (d.state<>'active' OR NOT (n.moderator_id=ANY(d.moderators)))
        ''', (pair['source_id'],))
    return True
