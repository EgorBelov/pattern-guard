from datetime import timedelta

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pguard_tg.db.sources.connections import change


async def lookup(conn, user, token, now):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            SELECT s.*, d.revision AS draft_revision, d.draft FROM rule_drafts d JOIN sources s USING(source_id)
            WHERE d.token=%s AND d.owner_id=%s AND d.expires_at>%s AND s.owner_id=d.owner_id
              AND s.state<>'disconnected' AND d.owner_id=ANY(s.moderators)
        ''', (token, user, now))
        return await cur.fetchone()


async def save(conn, source, token, draft, now, previous=None):
    sid, owner, revision = source['source_id'], source['owner_id'], source['revision']
    if previous:
        cur = await conn.execute('''
            UPDATE rule_drafts SET token=%s,draft=%s,prompt_id=NULL WHERE source_id=%s AND owner_id=%s AND revision=%s
                AND token=%s AND expires_at>%s
        ''', (token, Jsonb(draft), sid, owner, revision, previous, now))
    else:
        cur = await conn.execute('''
            INSERT INTO rule_drafts(source_id,owner_id,revision,token,draft,expires_at)
            SELECT source_id,owner_id,revision,%s,%s,%s FROM sources
            WHERE source_id=%s AND owner_id=%s AND revision=%s AND state<>'disconnected'
            ON CONFLICT (source_id) DO UPDATE SET owner_id=excluded.owner_id, revision=excluded.revision,
                token=excluded.token, draft=excluded.draft, expires_at=excluded.expires_at, prompt_id=NULL
        ''', (token, Jsonb(draft), now + timedelta(minutes=5), sid, owner, revision))
    return cur.rowcount == 1


async def consume(conn, source, token, now):
    cur = await conn.execute('''
        DELETE FROM rule_drafts WHERE source_id=%s AND owner_id=%s AND revision=%s AND token=%s AND expires_at>%s
    ''', (source['source_id'], source['owner_id'], source['revision'], token, now))
    return cur.rowcount == 1


async def activate(conn, source, token, now, profile, version):
    if not await consume(conn, source, token, now):
        return False
    current = await conn.execute('''
        SELECT 1 FROM sources s JOIN recipients r ON r.user_id=s.owner_id
        WHERE s.source_id=%s AND s.owner_id=%s AND s.revision=%s AND s.state<>'disconnected'
          AND r.active AND r.private_chat_id=s.owner_id FOR UPDATE OF s,r
    ''', (source['source_id'], source['owner_id'], source['revision']))
    if not await current.fetchone() or not await change(conn, source, profile_id=profile, profile_version_id=version):
        return False
    restored = source['draft'].get('restore', {}).get('version_id')
    await conn.execute('''
        INSERT INTO rule_activations(source_id,revision,profile_id,version_id,restored_from,activated_at)
        VALUES (%s,%s,%s,%s,%s,%s)
    ''', (source['source_id'], source['revision'] + 1, profile, version, restored, now))
    return True


async def bind_input(conn, user, token, mid):
    await conn.execute('UPDATE rule_drafts SET prompt_id=%s WHERE owner_id=%s AND token=%s', (mid, user, token))


async def input_token(conn, user, mid, now):
    row = await (await conn.execute('''
        SELECT token FROM rule_drafts WHERE owner_id=%s AND prompt_id=%s AND expires_at>%s
    ''', (user, mid, now))).fetchone()
    return row[0] if row else None


async def activated(conn, source, versions):
    rows = await conn.execute('''
        SELECT version_id,activated_at,restored_from FROM rule_activations
        WHERE source_id=%s AND version_id=ANY(%s::uuid[]) ORDER BY revision
    ''', (source['source_id'], versions))
    return {str(version): (stamp, restored) for version, stamp, restored in await rows.fetchall()}


async def samples(conn, source, now, hours, behavior):
    # Only current heads of this source, within retention and today's consent. No context or user IDs.
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute('''
            SELECT CASE WHEN s.status='completed' THEN m.body END AS text,
                   m.reply_to_message_id IS NOT NULL AS context_expected,
                   CASE WHEN s.status='completed' THEN s.result->'verdict' END AS verdict
            FROM messages m JOIN message_heads h USING(chat_id,message_id,version)
            JOIN source_chats b ON b.chat_id=m.chat_id
            JOIN intake_routes r ON r.chat_id=m.chat_id AND r.kind=m.kind AND r.enabled
            LEFT JOIN submissions s ON (s.chat_id,s.message_id,s.version)=(m.chat_id,m.message_id,m.version)
            WHERE b.source_id=%s AND m.expires_at>%s AND m.received_at BETWEEN %s AND %s
              AND m.skip_reason IS NULL AND m.link_status IN ('post','linked','chat')
              AND (m.kind<>'post' OR %s) AND (m.kind<>'comment' OR %s)
            ORDER BY m.received_at DESC,m.chat_id,m.message_id LIMIT 101
        ''', (source['source_id'], now, now - timedelta(hours=hours), now,
              behavior.moderate_channel_posts, behavior.moderate_comments))
        return await cur.fetchall()
