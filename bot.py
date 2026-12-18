import asyncio
import json
from contextlib import aclosing

from aiogram import Dispatcher, F
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

import config as c
from ai_agent import analyze_lead_pain
from outreach import mobile
from parser import exclude, parse

SEARCH, STATS = "🔍 Запустить поиск", "📊 Статистика"
TOGGLE, LIST = "⏸ Пауза / ▶️ Старт рассылки", "📋 Карточки"
MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=x) for x in row]
        for row in [[SEARCH, STATS], [LIST, TOGGLE]]
    ],
    resize_keyboard=True,
)
HELP = """Введите нишу и город через | или используйте меню.
/list 0 — список, число задаёт сдвиг
/lead 5 — карточка и диалог
/allow 5 @username источник согласия — разрешить контакт
/stop 5 — отключить сообщения
/cancel — остановить поиск
Не выдавайте разрешение без согласия на Telegram и обработку переписки. После запуска отправка на паузе."""


class Panel:
    def __init__(self, bot, db):
        self.bot, self.db = bot, db
        self.dp = Dispatcher()
        self.dp.message.register(
            self.handle, F.from_user.id == c.ADMIN, F.chat.type == "private", F.text
        )
        self.search = None
        self.worker = None

    async def notify(self, text):
        await self.bot.send_message(c.ADMIN, text, disable_web_page_preview=True)

    async def report(self, i, title="Карточка"):
        d = await self.db.one("SELECT * FROM leads WHERE id=?", i)
        if not d:
            return await self.notify("ID не найден")
        text = f"{title} #{i} · {d['name']}\n{d['pain_summary']}\n"
        text += json.dumps(d, ensure_ascii=False, indent=1)
        for msg in await self.db.history(i):
            text += f"\n{msg['timestamp']} {msg['role']} · {msg['text']}"
        for n in range(0, len(text), 3000):
            await self.notify(text[n : n + 3000])

    async def run_search(self, niche, city):
        stats = {"errors": 0}
        targets = skipped = duplicates = 0
        reason = "Поиск завершён"
        try:
            async with aclosing(parse(niche, city, stats)) as results:
                async for d in results:
                    if await self.db.one(
                        "SELECT id FROM leads WHERE source=?", d["source"]
                    ):
                        duplicates += 1
                        continue
                    why = exclude(d)
                    if not why:
                        result = await analyze_lead_pain(d)
                        if result["is_target"]:
                            d.update(
                                first_message=result["first_message"],
                                pain_summary=result["pain_summary"],
                            )
                        else:
                            why = result["reason"]
                    if why:
                        d.update(status="filtered_out", pain_summary=why)
                        skipped += 1
                    else:
                        d["status"] = "new"
                        targets += 1
                    await self.db.add(d)
        except asyncio.CancelledError:
            reason = "Поиск отменён"
        except RuntimeError as exc:
            reason = str(exc)[:250]
        except Exception as exc:
            reason = f"Поиск остановлен ({type(exc).__name__}). Проверьте Chromium, модель, ключ и квоты."
        await self.notify(
            f"{reason}\nЦелевых добавлено {targets}, ждут согласия. Отсеяно {skipped}, "
            f"повторов {duplicates}, ошибок карточек {stats['errors']}.\n"
            + await self.db.stats()
        )

    async def handle(self, m):
        text = m.text.strip()
        parts = text.split(maxsplit=3)
        cmd = parts[0] if parts else ""
        if cmd in ("/start", "/help"):
            return await m.answer(HELP, reply_markup=MENU)
        if text == SEARCH:
            return await m.answer("Введите нишу и город, например автосервис | Казань")
        if text in (STATS, "/stats"):
            return await m.answer(
                await self.db.stats()
                + (
                    "\nРассылка включена"
                    if self.worker.enabled
                    else "\nРассылка на паузе"
                )
            )
        if text == TOGGLE:
            self.worker.enabled = not self.worker.enabled
            return await m.answer(
                "Первые сообщения включены"
                if self.worker.enabled
                else "Первые сообщения на паузе"
            )
        active = self.search and not self.search.done()
        if cmd == "/cancel":
            if active:
                self.search.cancel()
            return await m.answer("Останавливаю" if active else "Активного поиска нет")
        if text == LIST or cmd == "/list":
            offset = (
                int(parts[1])
                if len(parts) > 1
                and parts[1].isascii()
                and parts[1].isdigit()
                and len(parts[1]) < 10
                else 0
            )
            rows = await self.db.rows(
                """SELECT * FROM leads WHERE status!='filtered_out'
                ORDER BY id DESC LIMIT 10 OFFSET ?""",
                offset,
            )
            return await m.answer(
                "\n".join(
                    f"#{r['id']} {r['name'][:70]} · {r['status']} "
                    f"{'⛔' if r['hold'] else '✓' if r['consent'] else ''}"
                    for r in rows
                )
                + f"\nДалее /list {offset + 10}"
                if rows
                else "Нет карточек"
            )
        if cmd in ("/allow", "/stop", "/lead"):
            if (
                len(parts) < 2
                or not parts[1].isascii()
                or not parts[1].isdigit()
                or len(parts[1]) > 12
            ):
                return await m.answer(HELP)
            i = int(parts[1])
            if cmd == "/lead":
                return await self.report(i)
            async with self.worker.rpc:
                if cmd == "/stop":
                    changed = await self.db.run(
                        "UPDATE leads SET status='rejected',hold=1,consent=NULL WHERE id=?",
                        i,
                    )
                    return await m.answer(
                        "Сообщения отключены" if changed else "ID не найден"
                    )
                d = await self.db.one(
                    "SELECT * FROM leads WHERE id=? AND status='new' AND hold=0", i
                )
                if not d or len(parts) != 4 or len(parts[3]) < 5:
                    return await m.answer(
                        "Проверьте статус, ID и источник согласия.\n" + HELP
                    )
                address = (
                    "@" + d["tg_username"]
                    if d["tg_username"]
                    else mobile(d["phone"])
                    if c.PHONE
                    else None
                )
                if address != parts[2].lower():
                    return await m.answer(
                        "Нужен точный контакт из карточки. Проверка телефонов требует PHONE_LIMIT."
                    )
                await self.db.run(
                    "UPDATE leads SET consent=? WHERE id=?",
                    c.now().isoformat() + " " + parts[3][:300],
                    i,
                )
                return await m.answer(f"#{i} в очереди. Состояние отправки в /stats")
        if text.count("|") == 1:
            niche, city = map(str.strip, text.split("|"))
            if active:
                return await m.answer("Поиск уже выполняется")
            if niche and city and len(text) <= 150:
                self.search = asyncio.create_task(self.run_search(niche, city))
                return await m.answer("Поиск запущен. Для отмены /cancel")
        await m.answer(HELP, reply_markup=MENU)
