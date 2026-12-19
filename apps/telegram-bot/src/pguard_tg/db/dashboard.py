async def status(conn, channels, now):
    cur = await conn.execute(
        """
        SELECT count(*), coalesce(extract(epoch FROM %s-min(m.received_at)
            FILTER (WHERE s.status='pending_submit')),0)::bigint FROM submissions s
        JOIN messages m USING(chat_id,message_id,version)
        JOIN source_chats b ON s.chat_id=b.chat_id JOIN sources p USING(source_id)
        WHERE coalesce(p.channel_id,p.chat_id)=ANY(%s) AND s.status IN ('pending_submit','submitted','stalled')
    """,
        (now, channels),
    )
    jobs, delay = await cur.fetchone()
    unknown, blocked = await (
        await conn.execute(
            """
        SELECT count(*) FILTER (WHERE n.delivery_status='unknown'),count(DISTINCT r.user_id) FILTER (WHERE NOT r.active)
        FROM notifications n JOIN case_details d ON d.id=n.case_id JOIN recipients r ON r.user_id=n.moderator_id
        WHERE d.primary_id=ANY(%s)
    """,
            (channels,),
        )
    ).fetchone()
    (poll,) = await (await conn.execute("SELECT last_poll_at FROM polling_state")).fetchone()
    return jobs, delay, unknown, blocked, poll


async def redacted(conn, user, message_id):
    expired = await (
        await conn.execute(
            """SELECT 1 FROM private_redactions
            WHERE user_id=%s AND message_id=%s""",
            (user, message_id),
        )
    ).fetchone()
    return expired


async def active(conn, user):
    started = await (
        await conn.execute(
            """SELECT 1 FROM recipients WHERE user_id=%s AND private_chat_id=%s AND active""", (user, user)
        )
    ).fetchone()
    return started


async def open_digest(conn, channels, user, message_id):
    result = await conn.execute(
        """UPDATE recipients SET digest_seen=greatest(digest_high,
        coalesce((SELECT max(id) FROM case_details WHERE primary_id=ANY(%s) AND current_version),0)),
        digest_count=0,digest_mid=NULL,digest_remind=false WHERE user_id=%s AND digest_mid=%s""",
        (channels, user, message_id),
    )
    return result.rowcount


async def register(conn, user):
    await conn.execute(
        """
        INSERT INTO recipients(user_id,private_chat_id) VALUES (%s,%s)
        ON CONFLICT (user_id) DO UPDATE SET active=true,private_chat_id=excluded.private_chat_id
    """,
        (user, user),
    )


async def counts(conn, channels, now):
    counts = await (
        await conn.execute(
            """
        SELECT kind,count(*) FROM case_details WHERE primary_id=ANY(%s)
        AND state='active' AND current_version AND expires_at>%s GROUP BY kind
    """,
            (channels, now),
        )
    ).fetchall()
    return counts


async def oldest(conn, channels, now):
    (oldest,) = await (
        await conn.execute(
            """SELECT min(s.finished_at) FROM case_details d
        JOIN submissions s ON s.id=d.submission_id WHERE d.primary_id=ANY(%s) AND d.state='active'
        AND d.current_version AND d.expires_at>%s""",
            (channels, now),
        )
    ).fetchone()
    return oldest


async def mark_seen(conn, channels, now, user):
    await conn.execute(
        """UPDATE recipients SET digest_seen=greatest(digest_seen,coalesce((
        SELECT max(id) FROM case_details WHERE primary_id=ANY(%s) AND current_version
          AND state='active' AND expires_at>%s),0)),digest_remind=false
        WHERE user_id=%s AND notice_mode='digest' """,
        (channels, now, user),
    )


async def streaming(conn, user, now):
    return await (
        await conn.execute("SELECT 1 FROM stream_views WHERE user_id=%s AND active_until>%s", (user, now))
    ).fetchone()
