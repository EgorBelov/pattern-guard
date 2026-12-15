import re

from ..app.diagnostics import require_admin
from ..db import cases
from . import render
from .dialog import DENIED, reply


async def prepare(conn, dialog, telegram, now):
    match = re.fullmatch(r'r:([1-9][0-9]{0,18}):([kai])', dialog.command) if dialog.callback else None
    command = re.fullmatch(r'/case ([1-9][0-9]{0,18})', dialog.command)
    if not (match or command) or (cid := int((match or command)[1])) >= 2**63:
        return reply(DENIED)
    user, mid = dialog.user, dialog.message_id if match else None
    case = await cases.get(conn, cid, user, now, message=mid)
    if not case:
        return reply(DENIED)
    await require_admin(telegram, case['channel_id'], user)

    async def save(conn, now):
        if match and match[2] != 'i':
            action = {'k': 'keep', 'a': 'acknowledge'}[match[2]]
            if await cases.decide(conn, case, user, mid, action, now):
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
