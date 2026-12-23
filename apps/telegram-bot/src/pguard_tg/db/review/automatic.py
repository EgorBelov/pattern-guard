"""Auto-deletion policy. Model retries are allowed; deletion actions are not repeated."""
from datetime import timedelta

from psycopg.rows import dict_row


def eligible(verdict):
    if not isinstance(verdict, dict):
        return False
    if verdict.get('schema_version') == '11':
        scores = verdict.get('signals')
        matched = verdict.get('matched_signals')
        if not (isinstance(scores, dict) and isinstance(matched, list) and matched
                and all(isinstance(code, str) and type(scores.get(code)) is int and scores[code] > 0 for code in matched)):
            return False
    if verdict.get('action') is not None:
        # New profiles carry the owner's per-level decision. The one-pass
        # verdict must still prove a certain delete-level class. The core
        # evaluates per-class doubts, so this verdict may remain globally
        # uncertain or carry needs_context for another class. Configured
        # LLM retries may make model_calls larger than one.
        scores = verdict.get('signals')
        per_class = (
            isinstance(verdict.get('uncertain_signals'), list)
            and all(isinstance(code, str) for code in verdict['uncertain_signals'])
        )
        return (
            verdict.get('schema_version') in ('7', '11')
            and verdict.get('action') == 'delete'
            and verdict.get('provider') != 'mock'
            and verdict.get('recommendation') == 'review'
            and verdict.get('reason') == 'moderation_signal'
            and verdict.get('confidence') in ('certain', 'uncertain')
            and type(verdict.get('model_calls')) is int and verdict.get('model_calls') >= 1
            and not verdict.get('refinement')
            and isinstance(scores, dict)
            and (per_class or (
                verdict.get('confidence') == 'certain'
                and scores.get('needs_context') is False
            ))
        )
    if not (
        verdict.get('schema_version') in ('7', '11') and verdict.get('prompt_version') in ('26', '27', '42')
        and verdict.get('model') == 'GigaChat/GigaChat-4-708B-A41'
        and verdict.get('provider') == 'gigachat' and verdict.get('confidence') == 'certain'
        and verdict.get('reason') == 'moderation_signal' and verdict.get('recommendation') == 'review'
        and type(verdict.get('model_calls')) is int and verdict.get('model_calls') >= 1
        and not verdict.get('refinement')
    ):
        return False
    scores = verdict.get('signals')
    matched = verdict.get('matched_signals')
    if not isinstance(scores, dict) or scores.get('needs_context') is not False or not isinstance(matched, list):
        return False
    evidence = scores.get('evidence')
    if not isinstance(evidence, list):
        return False
    for code, levels in [('spam', (1,)), ('harassment', (2, 3)), ('identity_attack', (2, 3))]:
        if (code in matched and type(scores.get(code)) is int and scores[code] in levels
                and any(isinstance(e, dict) and e.get('signal') == code and e.get('quote') for e in evidence)):
            return True
    return False


async def target(conn, cid, now, *, pending):
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute("""
            SELECT t.* FROM auto_targets t
            WHERE t.id=%s AND t.tg_date>%s AND t.tg_date<=%s AND t.expires_at>%s
              AND (t.context_expires_at IS NULL OR t.context_expires_at>%s)
              AND ((NOT %s AND t.status='open') OR (%s AND t.decision='delete'
                   AND t.decided_by=t.owner_id AND EXISTS (SELECT 1 FROM moderation_actions a
                   WHERE a.case_id=t.id AND a.automatic AND a.status='pending')))
        """, (cid, now - timedelta(hours=48), now, now, now, pending, pending))
        row = await cur.fetchone()
        return row if row and eligible(row['verdict']) else None


async def schedule(conn, cid, now):
    row = await target(conn, cid, now, pending=False)
    if not row:
        return False
    await conn.execute("""UPDATE review_cases SET status='resolved',decision='delete',
                          decided_by=%s,decided_at=%s WHERE id=%s""", (row['owner_id'], now, cid))
    await conn.execute("""INSERT INTO moderation_actions(case_id,status,automatic)
                          VALUES (%s,'pending',true)""", (cid,))
    return True


async def reopen(conn, cid, now):
    from pguard_tg.db.review.cases import backfill
    # Keep the error on the case and free the action slot for a human decision.
    row = await (await conn.execute("""
        DELETE FROM moderation_actions WHERE case_id=%s AND automatic
          AND status IN ('failed','cancelled') RETURNING error_code
    """, (cid,))).fetchone()
    if row:
        await conn.execute("""
            UPDATE review_cases SET status='open',decision=NULL,decided_by=NULL,decided_at=NULL,
                auto_error=%s WHERE id=%s
        """, (row[0], cid))
        await backfill(conn, now, case_id=cid)
