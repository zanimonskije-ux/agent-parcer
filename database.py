import asyncio
import time
from contextlib import asynccontextmanager

import aiosqlite

import config as c

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS leads(
 id INTEGER PRIMARY KEY, source TEXT UNIQUE NOT NULL, name TEXT, category TEXT,
 city TEXT, branches_count INTEGER, rating REAL, reviews_count INTEGER,
 phone TEXT, tg_username TEXT, website_url TEXT, socials TEXT, reviews_text TEXT,
 audit TEXT, pain_summary TEXT, first_message TEXT, status TEXT DEFAULT 'new'
 CHECK(status IN ('new','filtered_out','contacted','in_dialog','hot_lead','rejected')),
 created_at TEXT DEFAULT CURRENT_TIMESTAMP, last_message_at TEXT,
 consent TEXT, peer INTEGER UNIQUE, hold INTEGER DEFAULT 0, notified INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS messages(
 id INTEGER PRIMARY KEY, lead_id INTEGER REFERENCES leads(id),
 role TEXT CHECK(role IN ('assistant','user')), text TEXT,
 timestamp TEXT DEFAULT CURRENT_TIMESTAMP, remote_id INTEGER, UNIQUE(lead_id,remote_id));
CREATE TABLE IF NOT EXISTS attempts(
 kind TEXT, day TEXT, until_ts REAL, lead_id INTEGER, sent INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS limits(key TEXT PRIMARY KEY, until_ts REAL);
"""


class DB:
    def __init__(self):
        self.lock = asyncio.Lock()

    async def open(self, path=c.ROOT / "leads.db"):
        self.conn = await aiosqlite.connect(path, isolation_level=None)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(SCHEMA)

    @asynccontextmanager
    async def transaction(self):
        async with self.lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn.execute
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    async def rows(self, sql, *args):
        async with self.lock:
            return [dict(r) for r in await self.conn.execute_fetchall(sql, args)]

    async def one(self, sql, *args):
        return next(iter(await self.rows(sql, *args)), None)

    async def run(self, sql, *args):
        async with self.lock:
            return (await self.conn.execute(sql, args)).rowcount

    async def add(self, data):
        fields = (
            "source name category city branches_count rating reviews_count phone "
            "tg_username website_url socials reviews_text audit pain_summary first_message status"
        ).split()
        return await self.run(
            f"INSERT INTO leads({','.join(fields)}) VALUES "
            f"({','.join('?' for _ in fields)}) ON CONFLICT(source) DO NOTHING",
            *(data.get(k) for k in fields),
        )

    async def history(self, i):
        return await self.rows(
            "SELECT role,text,timestamp FROM messages WHERE lead_id=? ORDER BY id", i
        )

    async def record(self, i, role, text, mid, status):
        async with self.transaction() as execute:
            cur = await execute(
                "INSERT OR IGNORE INTO messages(lead_id,role,text,remote_id) VALUES(?,?,?,?)",
                (i, role, text, mid),
            )
            if not cur.rowcount:
                return False
            await execute(
                "UPDATE leads SET status=?,last_message_at=CURRENT_TIMESTAMP WHERE id=?",
                (status, i),
            )
            if status == "contacted":
                await execute(
                    "UPDATE attempts SET sent=1 WHERE kind='first' AND lead_id=?", (i,)
                )
            return True

    async def reserve(self, kind, i, delay, now):
        limits = {"first": c.DAILY}
        if kind == "phone":
            limits["phone"] = c.PHONE
        if not 10 <= now.hour < 19:
            return False
        async with self.transaction() as execute:
            for key, limit in limits.items():
                row = await (
                    await execute(
                        "SELECT count(*) FILTER(WHERE day=?),max(until_ts) FROM attempts WHERE kind=?",
                        (now.date().isoformat(), key),
                    )
                ).fetchone()
                if row[0] >= limit or (row[1] or 0) > now.timestamp():
                    return False
            cur = await execute(
                "UPDATE leads SET hold=1 WHERE id=? AND status='new' AND hold=0 AND consent IS NOT NULL",
                (i,),
            )
            if not cur.rowcount:
                return False
            for key in limits:
                await execute(
                    "INSERT INTO attempts(kind,day,until_ts,lead_id) VALUES(?,?,?,?)",
                    (key, now.date().isoformat(), now.timestamp() + delay, i),
                )
            return True

    async def blocked(self):
        row = await self.one("SELECT until_ts FROM limits WHERE key='flood'")
        return bool(row and row["until_ts"] > time.time())

    async def stats(self):
        r = await self.one(
            """SELECT count(*) total,count(*) FILTER(WHERE status='new') fresh,
          count(*) FILTER(WHERE status='new' AND consent IS NOT NULL AND hold=0) ready,
          count(*) FILTER(WHERE status='in_dialog') dialog,
          count(*) FILTER(WHERE status='hot_lead') hot,
          (SELECT count(*) FROM attempts WHERE day=? AND sent=1) sent FROM leads""",
            c.now().date().isoformat(),
        )
        return (
            "Всего {total}\nНовых {fresh}\nВ очереди {ready}\nОтправлено сегодня {sent}"
            "\nВ диалоге {dialog}\nГорячих {hot}"
        ).format(**r)
