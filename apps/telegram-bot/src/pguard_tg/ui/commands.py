import asyncio
import re
from dataclasses import replace
from html import escape

from pguard_tg.db.review import cases
from pguard_tg.db.sources import connections as db
from pguard_tg.db.sources import registration
from pguard_tg.db.sources import rules as rule_db
from pguard_tg.ui import audit, menu, stream
from pguard_tg.ui.editor import rules
from pguard_tg.ui.review import decisions, digest, panels
from pguard_tg.ui.sources import connections, team

from ..app.diagnostics import require_access
from ..clients.common import ApiError
from ..db import dashboard
from .dialog import DENIED, parse, reply
from .render import button, keyboard, short


async def accessible(conn, telegram, user):
    sources = []
    for source in await db.sources(conn, user=user):
        if source["state"] == "disconnected":
            continue
        try:
            await require_access(telegram, db.primary_id(source), source["discussion_chat_id"], user)
        except ApiError:
            continue
        sources.append(source)
    return sources


async def status(conn, sources, guard, now, settings, details=False):
    channels = [db.primary_id(p) for p in sources]
    jobs, delay, unknown, blocked, poll = await dashboard.status(conn, channels, now)
    ready = False
    try:
        info = await guard.status()
        ready = info.accepting_messages and info.workers_active > 0
        mode = "принимает" if info.accepting_messages else "не принимает"
        api = f"API доступен · очередь {mode} задания · воркеров: {info.workers_active}"
        if any(not p["profile_version_id"] and p["profile_id"] not in info.profiles for p in sources):
            api += "\nВнимание: не все профили доступны."
    except ApiError:
        api = "API недоступен"
    profiles = ", ".join(sorted({p["profile_id"] for p in sources})) or "—"
    paused = sum(p["state"] == "paused" for p in sources)
    state = f"Работает: {len(sources) - paused} · на паузе: {paused}"
    if paused:
        state += "\nИсточники → Настройки → Управление → Возобновить"
    if not details:
        health = "Проверка работает" if ready else "Проверка задерживается. Повторите позже."
        if "Внимание" in api:
            health = "Проверьте выбранные профили в источниках."
        return reply(
            f"{state}\n{health}\nВ обработке: {jobs} · ожидание отправки: {max(0, delay)} с",
            keyboard([button("Технические детали", "/status_full")]),
        )
    return reply(
        escape(
            f"{state}\n{api}\nПоследний опрос Telegram: {poll or '—'}\nЛокально не завершено: {jobs}"
            f"\nСтарейшая отправка: {max(0, delay)} с\nДоставка неизвестна: {unknown}"
            f"\nОтключено получателей: {blocked}\nПрофили: {short(profiles, 500)}\nУдаление: {'по настройкам источника' if settings.behavior.deletion_enabled else 'выключено'}"
        )
    )


async def _prepare(conn, dialog, telegram, settings, guard, now):
    user, command = dialog.user, dialog.command
    if command.startswith(("t:", "/start team_")) or command in ("users_shared", "/teamlink"):
        return await team.prepare(conn, dialog, telegram, settings, guard, now)
    view = None
    if command.startswith("q:"):
        selection = await panels.prepare(conn, dialog, telegram, settings, now)
        if not selection:
            return reply(
                "Кнопка устарела. Откройте очередь заново.", keyboard([button("Обновить", "/pending")])
            )
        view, command = selection
        dialog = replace(dialog, command=command)
        if command.startswith("page:"):
            command = "/pending " + command[5:] + (f" {view['channel']}" if view["channel"] else "")
    handler = await audit.prepare(conn, dialog, telegram, settings, guard, now)
    if handler is not None:
        return handler
    tg = settings.telegram
    invitation = None
    if command.startswith("/start "):
        match = re.fullmatch(r"/start ([A-Za-z0-9_-]{43})", command)
        if not match or dialog.callback or tg.registration != "invite":
            return reply(DENIED)
        invitation = match[1]
        command = "/start"
    setup = await registration.allowed(conn, tg, user)
    if dialog.callback and command.startswith(("c:", "notices:", "e:")):
        expired = await dashboard.redacted(conn, user, dialog.message_id)
        if expired:
            return reply("Эта панель устарела. Вернитесь в главное меню.")
    if not view and command.startswith(("r:", "/case ")):
        return await decisions.prepare(conn, dialog, telegram, now, settings)
    started = await dashboard.active(conn, user)
    if command != "/start" and not started:
        return reply(DENIED)
    if command.startswith(("confirm:", "cancel:")) or command in (
        "connect",
        "connect_chat",
        "shared",
        "/cancel",
    ):
        return await connections.selection(conn, dialog, telegram, settings, guard, now)
    if (command.startswith("e:") and dialog.callback) or (command == "rule_input" and not dialog.callback):
        return await rules.prepare(conn, dialog, telegram, settings, guard, now)
    if command.startswith(("c:", "/profile ", "/add ", "/remove ")):
        return await connections.manage(conn, dialog, telegram, settings, guard, now)
    sources = await accessible(conn, telegram, user)
    channels = [db.primary_id(p) for p in sources]
    if view and command == "next":
        screen = await panels.page(conn, channels, view["page_after"], now, view["channel"])
        if not screen.ids:

            async def empty(conn, now):
                return screen

            return empty
        view["page_after"] = screen.after
        command = f"open:{screen.ids[0]}"
    if view and command.startswith(("open:", "r:")):
        return await panels.card(conn, dialog, telegram, settings, now, view, command, channels)
    if not setup and not sources and not invitation:
        if command == "/start" and tg.registration == "invite":
            return reply("Для подключения источника запросите приглашение у администратора.")
        if command == "/start":
            return reply(
                "Доступ закрыт. Попросите администратора бота добавить вас в список "
                "или владельца источника назначить вас модератором."
            )
        return reply(DENIED)
    if dialog.callback and command.split(":")[0] == "notices":
        return digest.preferences(user, command.partition(":")[2])
    if dialog.callback and command == "digest":

        async def open_digest(conn, now):
            result = await dashboard.open_digest(conn, channels, user, dialog.message_id)
            if not result:
                return "Сводка устарела.", keyboard([button("В меню", "home")])
            return await panels.page(conn, channels, 0, now)

        return open_digest
    if command == "more":
        return reply("Дополнительные команды", menu.more(await dashboard.streaming(conn, user, now)))
    if command.split(" ", 1)[0] in ("/stream", "/stopstream", "/last", "/stats", "/stats_full"):
        return await stream.prepare(conn, dialog, telegram, settings, guard, now, sources)
    connect = (
        [button("Подключить канал", "connect"), button("Подключить чат", "connect_chat")]
        if setup or invitation
        else []
    )
    if command in ("/start", "home"):

        async def show_home(conn, now):
            if command == "/start":
                if invitation and not setup and not await registration.claim(conn, user, invitation, now):
                    return "Приглашение недействительно или истекло. Запросите новое.", None
                await dashboard.register(conn, user)
                await cases.backfill(conn, now, user=user, channels=channels)
            counts = await dashboard.counts(conn, channels, now)
            text, markup = menu.home(sources, connect, dict(counts))
            if counts:
                oldest = await dashboard.oldest(conn, channels, now)
                if oldest:
                    text += (
                        f"\nСамое долгое ожидание · {max(0, int((now - oldest).total_seconds() // 60))} мин"
                    )
            return text, markup

        return show_home
    if command in ("connections", "/connections"):
        rows, lines = [], ["<b>Источники</b>"]
        for index, p in enumerate(sources, 1):
            cid = db.primary_id(p)
            label = connections.label(p)
            lines.append(f"{index}. {escape(label)} · {connections.STATES[p['state']]}")
            rows.append([button(f"{index}. {short(label, 30)}", f"source:{cid}")])
        return reply("\n".join(lines), keyboard(*rows, connect))
    if dialog.callback and (match := re.fullmatch(r"source:(-[0-9]{1,18})", command)):
        cid = int(match[1])
        if cid not in channels:
            return reply(DENIED)
        p = sources[channels.index(cid)]
        rows = [[button("На проверке", f"/pending 0 {cid}"), button("Статистика", f"/stats {cid}")]]
        if p["owner_id"] == user:
            rows.append([button("Настройки", f"c:{cid}:{p['revision']}:show")])
        title = p["channel_title"] or p["group_title"] or str(cid)
        return reply(
            f"{escape(title)} · {connections.STATES[p['state']]}",
            keyboard(*rows, [button("‹ Источники", "connections")]),
        )
    if command in ("/status", "/status_full"):
        if not sources:
            return reply("Нет доступных подключений. Откройте /connections.")
        return await status(conn, sources, guard, now, settings, command == "/status_full")
    if command == "/case":
        return reply("Укажите номер для восстановления, например /case 123. Очередь доступна через /pending.")
    if match := re.fullmatch(r"/pending(?: ([0-9]{1,18})(?: (-[0-9]{1,18}))?)?", command):

        async def pending(conn, now):
            if not match[2]:
                await dashboard.mark_seen(conn, channels, now, user)
            return await panels.page(
                conn, channels, int(match[1] or 0), now, int(match[2]) if match[2] else None
            )

        return pending
    return reply(
        "/start — меню и регистрация уведомлений\n/connections — подключения и настройки\n"
        "/pending — очередь проверки\n/case 123 — восстановить карточку\n/status — состояние сервиса\n"
        "/last 20 — последние сообщения (1–50)\n/stream — лента на 15 минут\n"
        "/stopstream — остановить ленту\n/stats — сводка за сутки и технические детали\n\n"
        "Завершение проверки сохраняет пост. После «Оставить» можно указать причину в течение 10 минут."
    )


async def prepare(conn, update, telegram, settings, guard, now):
    """Keep remote checks outside the receipt transaction; the returned handler runs inside it."""

    async def ack():
        query = update.get("callback_query")
        if isinstance(query, dict) and isinstance(query.get("id"), str):
            try:
                async with asyncio.timeout(1):
                    await telegram.answer(query["id"])
            except (ApiError, TimeoutError):
                pass

    async def route():
        dialog = parse(update, rule_replies=True)
        if dialog and dialog.command == "rule_input" and not dialog.callback:
            data = dialog.shared
            token = None
            if data["bot"] == settings.telegram.bot_id:
                token = await rule_db.input_token(conn, dialog.user, data["mid"], now)
            if token:
                data["token"] = token
            else:
                dialog = parse(update)  # Ordinary commands in replies remain ordinary commands.
        if not dialog:
            return None, None
        try:
            return dialog.user, await _prepare(conn, dialog, telegram, settings, guard, now)
        except ApiError as exc:
            if exc.retryable:
                return dialog.user, reply("Не удалось проверить доступ. Попробуйте ещё раз.")
            return dialog.user, reply(DENIED)

    if "callback_query" not in update:
        return await route()
    _, result = await asyncio.gather(ack(), route())
    return result
