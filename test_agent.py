import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

import httpx
from openai import AsyncOpenAI
from telethon import errors, types

import ai_agent as ai
import config as c
import parser
from database import DB
from outreach import Outreach

NOW = datetime(2026, 1, 15, 10, tzinfo=c.ZONE)


class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        self.db = DB()
        await self.db.open(self.path)
        self.addAsyncCleanup(self.close)
        self.data = dict(
            name="Мастер",
            source="demo",
            status="new",
            tg_username="demo_user",
            pain_summary="В двух отзывах жалобы на запись",
            first_message="Показать прототип?",
        )
        await self.db.add(self.data)
        self.client = Mock()
        self.client.send_message = AsyncMock(return_value=Obj(id=5))
        self.worker = Outreach(self.client, self.db, AsyncMock())
        self.worker.enabled = True
        self.worker.lookup = AsyncMock(return_value=types.User(123))
        self.enterContext(patch.object(c, "now", return_value=NOW))
        self.enterContext(patch.object(c, "DAILY", 1))

    async def close(self):
        await self.db.conn.close()

    async def allow(self):
        await self.db.run("UPDATE leads SET consent='demo'")

    async def test_filters(self):
        for d in [
            dict(name="Додо Пицца"),
            dict(name="Вкусно — и точка"),
            dict(name="Тест", branches_count=4),
            dict(name="Тест", rating=3.9, reviews_count=1),
        ]:
            self.assertTrue(parser.exclude(d))
        self.assertFalse(
            parser.exclude(dict(name="Тест", rating=4.0, branches_count=3))
        )

    async def test_quota(self):
        await self.db.add(dict(self.data, source="other"))
        await self.allow()
        self.assertFalse(await self.db.reserve("first", 1, 240, NOW.replace(hour=19)))
        self.assertFalse(await self.db.reserve("first", 1, 240, NOW.replace(hour=9)))
        self.assertTrue(await self.db.reserve("first", 1, 240, NOW))
        await self.close()
        await self.db.open(self.path)
        with patch.object(c, "DAILY", 2):
            self.assertFalse(
                await self.db.reserve("first", 2, 240, NOW + timedelta(seconds=239))
            )
        with patch.object(c, "PHONE", 15):
            self.assertFalse(
                await self.db.reserve("phone", 2, 240, NOW + timedelta(hours=1))
            )
        self.assertTrue(await self.db.reserve("first", 2, 240, NOW + timedelta(days=1)))

    async def test_consent(self):
        await self.worker.first()
        self.worker.lookup.assert_not_awaited()
        await self.allow()
        await self.worker.first()
        await self.worker.first()
        self.client.send_message.assert_awaited_once()
        self.assertIn("Отправлено сегодня 1", await self.db.stats())
        self.assertFalse(await self.db.add(self.data))

    async def test_flood(self):
        await self.allow()
        self.worker.lookup.side_effect = errors.FloodWaitError(None, capture=60)
        await self.worker.first()
        self.assertTrue(await self.db.blocked())
        self.worker.notify.assert_awaited_once()

    async def test_events(self):
        await self.allow()
        await self.worker.first()
        with patch("outreach.random.randint", return_value=0):
            await self.worker.incoming(
                Obj(is_private=True, sender_id=123, raw_text="Сколько стоит?", id=6)
            )
            await self.worker.incoming(
                Obj(is_private=True, sender_id=123, raw_text="Не пишите", id=7)
            )
            await asyncio.gather(*self.worker.tasks)
        self.assertEqual(
            (await self.db.one("SELECT status FROM leads"))["status"], "rejected"
        )
        self.client.send_message.assert_awaited_once()

    async def test_conversion(self):
        await self.allow()
        await self.worker.first()
        with patch("outreach.random.randint", return_value=0):
            await self.worker.incoming(
                Obj(is_private=True, sender_id=123, raw_text="Давайте!", id=6)
            )
            await asyncio.gather(*self.worker.tasks)
        self.assertEqual(
            (await self.db.one("SELECT status FROM leads"))["status"], "hot_lead"
        )
        self.assertEqual(len(await self.db.history(1)), 2)

    async def test_model(self):
        def handler(req):
            self.assertNotIn(b"demo_user", req.content)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": '{"is_target":false,"reason":"Удобный сайт"}',
                            },
                        }
                    ]
                },
            )

        async with AsyncOpenAI(
            api_key="mock",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ) as client:
            with patch.object(ai, "client", client), patch.object(c, "MODEL", "mock"):
                self.assertFalse((await ai.analyze_lead_pain(self.data))["is_target"])

    async def test_chromium(self):
        async with parser.async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=c.CHROME)
            page = await browser.new_page()
            await page.set_content("""<h1>Мастер</h1><p>3 филиала</p><p>12 отзывов</p>
                <span class="business-rating-badge-view__rating-text">4,7</span>
                <a href="tel:+79000000000">Позвонить</a><a href="https://t.me/demo_user">TG</a>
                <a href="https://example.org/">Сайт</a>""")
            d = await parser.extract(page, "test", "сервис", "Москва")
            self.assertEqual(
                (d["rating"], d["branches_count"], d["reviews_count"]), (4.7, 3, 12)
            )
            self.assertEqual(d["tg_username"], "demo_user")
            self.assertEqual(d["website_url"], "https://example.org/")
            self.assertEqual(d["phone"], "+79000000000")
            await browser.close()

    async def test_mobile(self):
        async with parser.async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=c.CHROME)

            async def fixture(route):
                await route.fulfill(
                    status=200,
                    content_type="text/html; charset=utf-8",
                    body='<meta name="viewport" content="width=device-width"><title>Demo</title><div style="width:700px">100 ₽</div><form></form>',
                )

            with (
                patch.object(parser, "guard", fixture),
                patch.object(parser, "pause", AsyncMock()),
            ):
                result = await parser.audit(browser, "https://demo.invalid/")
            self.assertTrue(result["overflow"])
            self.assertTrue(result["has_form"])
            self.assertTrue(result["has_prices"])
            self.assertEqual(result["status"], 200)
            self.assertEqual(result["title"], "Demo")
            self.assertEqual(result["viewport"], "width=device-width")
            await browser.close()

    async def test_admin(self):
        from aiogram import Bot
        from aiogram.types import Update

        from bot import Panel

        async with Bot("111111:demo") as bot:
            with patch.object(c, "ADMIN", 12):
                panel = Panel(bot, self.db)
                panel.worker = self.worker
                with self.subTest("Доступ"):
                    for sender, chat in [(11, "private"), (12, "group")]:
                        update = Update.model_validate(
                            {
                                "update_id": 1,
                                "message": {
                                    "message_id": 1,
                                    "from": {
                                        "id": sender,
                                        "is_bot": False,
                                        "first_name": "Demo",
                                    },
                                    "chat": {"id": sender, "type": chat},
                                    "date": 1700000000,
                                    "text": "⏸ Пауза / ▶️ Старт рассылки",
                                },
                            }
                        )
                        with patch.object(Bot, "__call__", AsyncMock()) as api:
                            await panel.dp.feed_update(bot, update)
                            api.assert_not_awaited()
                            self.assertTrue(self.worker.enabled)

    async def test_modern_site_rejected_before_llm(self):
        with patch.object(ai, "ask", AsyncMock()) as ask:
            for text in (
                "Наши услуги",
                "Контакты",
                "Онлайн-запись",
                "Сайт в разработке. Цены от 200 ₽",
            ):
                audit = dict(
                    status=200, viewport="width=device-width", overflow=False, text=text
                )
                result = await ai.analyze_lead_pain(
                    dict(
                        self.data,
                        website_url="https://example.org",
                        audit=json.dumps(audit),
                        reviews_text="Клиенты жалуются",
                    )
                )
                self.assertEqual(
                    result,
                    {
                        "is_target": False,
                        "reason": "У компании уже есть современный рабочий сайт",
                    },
                )
            ask.assert_not_awaited()

    async def test_inconclusive_checks_do_not_qualify(self):
        with patch.object(ai, "ask", AsyncMock()) as ask:
            for audit in (
                None,
                "invalid",
                {"state": "тайм-аут"},
                {"status": 403},
                {"status": 429},
                {"status": 200},
                {
                    "status": 200,
                    "viewport": "width=device-width",
                    "overflow": False,
                    "text": "Сайт в разработке",
                    "has_form": True,
                },
            ):
                result = await ai.analyze_lead_pain(
                    dict(self.data, website_url="https://example.org", audit=audit)
                )
                self.assertFalse(result["is_target"])
            ask.assert_not_awaited()

    async def test_target_signals_and_tone(self):
        response = ai.Target(
            is_target=True,
            pain_summary="Нет отдельной формы заявки",
            first_message="В отзывах клиенты жалуются, что вы теряете заявки.",
        )

        async def model(*args):
            return response.model_copy()

        with patch.object(ai, "ask", AsyncMock(side_effect=model)) as ask:
            for url, audit in [
                ("", None),
                ("https://vk.com/demo", None),
                ("https://t.me/demo", None),
                ("https://wa.me/123", None),
                ("https://www.instagram.com/demo", None),
                ("https://example.org", {"status": 503}),
                ("https://example.org", {"unreachable": True}),
                ("https://example.org", {"status": 200, "viewport": ""}),
                ("https://example.org", {"status": 200, "overflow": True}),
                (
                    "https://example.org",
                    {
                        "status": 200,
                        "viewport": "width=device-width",
                        "overflow": False,
                        "text": "Домен продаётся",
                    },
                ),
            ]:
                result = await ai.analyze_lead_pain(
                    dict(self.data, website_url=url, audit=audit)
                )
                self.assertTrue(result["is_target"])
                self.assertNotIn("жалуются", result["first_message"])
                self.assertIn("бесплатно", result["first_message"])
                self.assertIn("Запрещены упрёки", ask.await_args.args[0])

    async def test_lead_card_and_alert(self):
        from bot import Panel

        panel = Panel(Mock(), self.db)
        panel.notify = AsyncMock()
        await self.db.run(
            """UPDATE leads SET category='Сервис',city='Казань',rating=4.9,reviews_count=25,
                phone='+79000000000',website_url='https://example.org',socials=?,
                reviews_text='SECRET_REVIEW',audit='SECRET_AUDIT',pain_summary=?""",
            "https://vk.com/demo\nhttps://t.me/demo_user",
            "Нет\nзаписи",
        )
        await self.db.run(
            "INSERT INTO messages(lead_id,role,text) VALUES(1,'user','SECRET_HISTORY')"
        )
        await panel.handle(Obj(text="/lead 1"))
        panel.notify.assert_awaited_once()
        card = panel.notify.await_args.args[0]
        self.assertEqual(len(card.splitlines()), 8)
        for token in (
            "#1",
            "Мастер",
            "Сервис",
            "Казань",
            "4.9",
            "25",
            "+79000000000",
            "https://example.org",
            "https://vk.com/demo",
            "Нет записи",
            "Показать прототип?",
            "new",
            "/allow 1 @demo_user",
        ):
            self.assertIn(token, card)
        self.assertNotIn("SECRET", card)
        await self.db.run("UPDATE leads SET status='hot_lead'")
        panel.notify.reset_mock()
        await panel.report(1, "🔥 Есть согласие на прототип")
        self.assertNotIn("/allow", panel.notify.await_args_list[0].args[0])
        self.assertIn("SECRET_HISTORY", panel.notify.await_args.args[0])
