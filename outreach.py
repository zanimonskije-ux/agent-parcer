import asyncio
import random
import re
import secrets
import time

from telethon import errors, events, functions, types

import ai_agent as ai
import config as c


def mobile(phone):
    number = re.sub(r"\D", "", (phone or "").split(",")[0])
    return "+7" + number[1:] if re.fullmatch("[78]9[0-9]{9}", number) else None


class Outreach:
    def __init__(self, client, db, notify):
        self.client, self.db, self.notify = client, db, notify
        self.enabled = False
        self.rpc = asyncio.Lock()
        self.pending = {}
        self.tasks = set()
        client.add_event_handler(self.incoming, events.NewMessage(incoming=True))

    async def flood(self, exc):
        await self.db.run(
            """INSERT INTO limits VALUES('flood',?) ON CONFLICT(key)
            DO UPDATE SET until_ts=max(until_ts,excluded.until_ts)""",
            time.time() + exc.seconds + 1,
        )
        await self.notify(
            f"Telegram FloodWait. Пауза {exc.seconds} с. Проверьте незавершённые контакты."
        )

    async def lookup(self, d):
        if d["tg_username"]:
            result = await self.client(
                functions.contacts.ResolveUsernameRequest(d["tg_username"])
            )
            return next(
                (
                    u
                    for u in result.users
                    if u.id == getattr(result.peer, "user_id", None)
                ),
                None,
            )
        phone = mobile(d["phone"])
        if not phone or not c.PHONE:
            return None
        existing = await self.client(functions.contacts.GetContactsRequest(hash=0))
        for user in existing.users:
            if user.phone and user.phone.lstrip("+") == phone[1:]:
                return user
        contact = types.InputPhoneContact(
            client_id=secrets.randbits(62),
            phone=phone,
            first_name=d["name"][:50],
            last_name="",
        )
        result = await self.client(functions.contacts.ImportContactsRequest([contact]))
        if result.retry_contacts:
            raise RuntimeError("Импорт отложен")
        if not result.imported:
            await self.client(functions.contacts.DeleteByPhonesRequest([phone]))
            return None
        return next(
            (u for u in result.users if u.id == result.imported[0].user_id), None
        )

    async def first(self):
        if not self.enabled or await self.db.blocked() or not 10 <= c.now().hour < 19:
            return
        d = await self.db.one("""SELECT * FROM leads WHERE status='new' AND hold=0
            AND consent IS NOT NULL ORDER BY tg_username IS NULL,id LIMIT 1""")
        if not d:
            return
        i = d["id"]
        delay = random.randint(c.MIN, c.MAX)
        async with self.rpc:
            if not self.enabled or await self.db.blocked():
                return
            kind = "first" if d["tg_username"] else "phone"
            if not await self.db.reserve(kind, i, delay, c.now()):
                return
            try:
                user = await self.lookup(d)
                if (
                    not isinstance(user, types.User)
                    or user.bot
                    or user.is_self
                    or user.deleted
                ):
                    await self.notify(
                        f"#{i} Личный аккаунт не найден. Отправка заблокирована."
                    )
                    return
                if not self.enabled or not 10 <= c.now().hour < 19:
                    await self.notify(f"#{i} Отправка прервана. Нужна проверка.")
                    return
                if not await self.db.run(
                    "UPDATE leads SET peer=? WHERE id=? AND status='new' AND consent IS NOT NULL",
                    user.id,
                    i,
                ):
                    return
                text = (
                    "Пишет автоматический помощник веб-разработчика.\n"
                    + d["first_message"]
                )
                msg = await self.client.send_message(
                    user, text, parse_mode=None, link_preview=False
                )
                await self.db.record(i, "assistant", text, msg.id, "contacted")
                await self.db.run(
                    "UPDATE attempts SET until_ts=max(until_ts,?) WHERE lead_id=?",
                    c.now().timestamp() + delay,
                    i,
                )
                await self.db.run("UPDATE leads SET hold=0 WHERE id=?", i)
            except errors.FloodWaitError as exc:
                await self.flood(exc)
            except Exception as exc:
                await self.notify(
                    f"#{i} {type(exc).__name__}. Проверьте адресата и историю вручную. Автоповтора нет."
                )

    async def incoming(self, event):
        if not event.is_private:
            return
        async with self.rpc:
            d = await self.db.one(
                "SELECT * FROM leads WHERE peer=? AND status IN ('contacted','in_dialog')",
                event.sender_id,
            )
            if not d:
                return
            i = d["id"]
            text = event.raw_text or "(вложение)"
            stop = ai.refusal(text)
            if not await self.db.record(
                i, "user", text, event.id, "rejected" if stop else "in_dialog"
            ):
                return
            self.pending[i] = event.id
            if stop or d["hold"]:
                return
            if not event.raw_text or len(text) > 1200:
                await self.manual(i)
                return
            task = asyncio.create_task(self.respond(d, event))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def manual(self, i):
        await self.db.run("UPDATE leads SET hold=1 WHERE id=?", i)
        await self.notify(f"#{i} Диалог передан владельцу. Откройте /lead {i}")

    async def respond(self, d, event):
        i = d["id"]
        try:
            await asyncio.sleep(random.randint(15, 40))
            if self.pending.get(i) != event.id:
                return
            history = await self.db.history(i)
            answer = await ai.generate_reply(d, history)
            async with self.rpc:
                if self.pending.get(i) != event.id or not await self.db.one(
                    "SELECT id FROM leads WHERE id=? AND status='in_dialog' AND hold=0",
                    i,
                ):
                    return
                if answer in (ai.HOT, ai.STOP):
                    status = "hot_lead" if answer == ai.HOT else "rejected"
                    await self.db.run("UPDATE leads SET status=? WHERE id=?", status, i)
                elif (
                    answer == ai.MANUAL or await self.db.blocked() or len(history) >= 12
                ):
                    await self.manual(i)
                else:
                    text = "Автопомощник · " + answer
                    msg = await self.client.send_message(
                        await event.get_input_sender(),
                        text,
                        parse_mode=None,
                        link_preview=False,
                    )
                    await self.db.record(i, "assistant", text, msg.id, "in_dialog")
        except errors.FloodWaitError as exc:
            await self.flood(exc)
            await self.manual(i)
        except Exception:
            await self.manual(i)

    async def worker(self, report):
        await self.db.run("""UPDATE leads SET hold=1 WHERE status='in_dialog' AND
          (SELECT role FROM messages WHERE lead_id=leads.id ORDER BY id DESC LIMIT 1)='user'""")
        while True:
            try:
                for d in await self.db.rows(
                    "SELECT id FROM leads WHERE status='hot_lead' AND notified=0"
                ):
                    await report(d["id"], "🔥 Есть согласие на прототип")
                    await self.db.run("UPDATE leads SET notified=1 WHERE id=?", d["id"])
                await self.first()
            except Exception as exc:
                print("Worker:", type(exc).__name__)
            await asyncio.sleep(5)
