"""Only explicit owner submissions belong here. No sender or group message metadata."""
from __future__ import annotations

import time
import unicodedata
from dataclasses import dataclass, field

from app.db.database import Database


RETENTION = 15 * 24 * 60 * 60


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


@dataclass(frozen=True)
class Sample:
    text: str = field(repr=False)
    label: str
    expires_at: int


class SampleStore:
    def __init__(self, database: Database, bot_id: int, chat_id: int | None):
        self.database = database
        self.bot_id = bot_id
        self.chat_id = chat_id

    async def purge(self) -> int | None:
        # Purge even after a bot/group change or when the filter is disabled.
        db = self.database.connection
        await db.execute("DELETE FROM spam_samples WHERE expires_at <= ?", (int(time.time()),))
        await db.commit()
        async with db.execute("SELECT MIN(expires_at) FROM spam_samples") as cursor:
            return (await cursor.fetchone())[0]

    async def active(self) -> tuple[Sample, ...]:
        async with self.database.connection.execute(
            """SELECT body, label, expires_at FROM spam_samples
               WHERE bot_id=? AND chat_id=? AND expires_at>? ORDER BY expires_at, body""",
            (self.bot_id, self.chat_id, int(time.time())),
        ) as cursor:
            return tuple(Sample(*row) for row in await cursor.fetchall())

    async def change(self, action: str, raw: str) -> bool:
        text = normalize(raw)
        if self.chat_id is None or not text or len(text) > 4096 or "\x00" in text:
            raise ValueError("Invalid training example")
        db = self.database.connection
        key = (self.bot_id, self.chat_id, text)
        if action == "forget":
            cursor = await db.execute(
                "DELETE FROM spam_samples WHERE bot_id=? AND chat_id=? AND body=?", key,
            )
        elif action in ("spam", "ham"):
            # Repeats don't increase weight or silently extend the retention window.
            now = int(time.time())
            cursor = await db.execute(
                """INSERT INTO spam_samples(bot_id,chat_id,body,label,expires_at) VALUES (?,?,?,?,?)
                   ON CONFLICT(bot_id,chat_id,body) DO UPDATE SET
                   label=excluded.label, expires_at=excluded.expires_at
                   WHERE label != excluded.label OR expires_at <= ?""",
                (*key, action, now + RETENTION, now),
            )
        else:
            raise ValueError("Invalid training action")
        await db.commit()
        return cursor.rowcount == 1
