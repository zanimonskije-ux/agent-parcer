import asyncio
import logging

from aiogram import Bot
from telethon import TelegramClient

import ai_agent
import config as c
from bot import Panel
from database import DB
from outreach import Outreach


async def main():
    c.validate()
    db = DB()
    bot = Bot(c.TOKEN)
    client = TelegramClient(
        str(c.ROOT / "account"), c.API_ID, c.HASH, flood_sleep_threshold=0
    )
    await db.open()
    panel = Panel(bot, db)
    worker = panel.worker = Outreach(client, db, panel.notify)
    tasks = []
    try:
        await bot.get_me()
        await client.start()
        await bot.delete_webhook(drop_pending_updates=True)
        print("Агент запущен. Откройте /start в управляющем боте.")
        tasks = [
            asyncio.create_task(
                panel.dp.start_polling(
                    bot, close_bot_session=False, handle_as_tasks=False
                )
            ),
            asyncio.create_task(worker.worker(panel.report)),
            asyncio.ensure_future(client.disconnected),
        ]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        worker.enabled = False
        for task in tasks[:2]:
            task.cancel()
        if panel.search:
            panel.search.cancel()
            tasks.append(panel.search)
        await client.disconnect()
        for task in worker.tasks:
            task.cancel()
        await asyncio.gather(*tasks, *worker.tasks, return_exceptions=True)
        if ai_agent.client:
            await ai_agent.client.close()
        await bot.session.close()
        await db.conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
