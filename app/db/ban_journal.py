"""Durable intents and receipts. No message bodies or Telegram update payloads."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

import aiosqlite

from app.db.database import Database


logger = logging.getLogger(__name__)


class BanJournal:
    def __init__(self, database: Database, chat_id: int) -> None:
        self.database = database
        self.chat_id = chat_id
        self._locks: WeakValueDictionary[tuple[str, int], asyncio.Lock] = WeakValueDictionary()
        self._changes: dict[tuple[int, int | None], int] = {}
        self._checks: dict[tuple[int, int], tuple[int, asyncio.Event]] = {}

    def lock(self, scope: str, user_id: int) -> asyncio.Lock:
        return self._locks.setdefault((scope, user_id), asyncio.Lock())

    @asynccontextmanager
    async def checking_member(self, bot_id: int, user_id: int, date: int) -> AsyncIterator[asyncio.Event]:
        # A concurrent chat_member can precede even the first journal insert.
        async with self.lock("target", user_id):
            changed = asyncio.Event()
            self._checks[bot_id, user_id] = (date, changed)
            try:
                yield changed
            finally:
                del self._checks[bot_id, user_id]

    def interrupt_check(self, bot_id: int, user_id: int, date: int) -> None:
        check = self._checks.get((bot_id, user_id))
        if check and date >= check[0]:
            check[1].set()

    async def _read(self, sql: str, *args: object) -> list[aiosqlite.Row]:
        async with self.database.connection.execute(sql, (self.chat_id, *args)) as cursor:
            return await cursor.fetchall()

    async def _write(self, sql: str, *args: object) -> int | None:
        connection = self.database.connection
        async with connection.execute(sql, (self.chat_id, *args)) as cursor:
            try:
                await connection.commit()
            except aiosqlite.Error:
                await connection.rollback()
                raise
            return cursor.lastrowid if cursor.rowcount else None

    async def grant(self, bot_id: int, user_id: int) -> int | None:
        rows = await self._read(
            "SELECT grant_id FROM ban_moderators WHERE chat_id=? AND bot_id=? AND user_id=?", bot_id, user_id,
        )
        return rows[0][0] if rows else None

    async def moderators(self, bot_id: int) -> list[int]:
        rows = await self._read("SELECT user_id FROM ban_moderators WHERE chat_id=? AND bot_id=? ORDER BY user_id", bot_id)
        return [row[0] for row in rows]

    async def set_moderator(self, bot_id: int, user_id: int, enabled: bool) -> None:
        if enabled:
            await self._write(
                "INSERT OR IGNORE INTO ban_moderators(chat_id,bot_id,user_id) VALUES(?,?,?)", bot_id, user_id,
            )
        else:
            await self._write(
                "DELETE FROM ban_moderators WHERE chat_id=? AND bot_id=? AND user_id=?", bot_id, user_id,
            )

    def observe_change(self, bot_id: int, user_id: int, date: int) -> None:
        # Publish this before the first await. Pending IDs only survive a failed
        # SQLite write. Bound the backlog during an extended storage outage.
        key = (bot_id, user_id)
        if len(self._changes) >= 512:
            key = (bot_id, None)  # conservatively retire all cards older than this change
        self._changes[key] = max(date, self._changes.get(key, 0))

    async def flush_changes(self, bot_id: int) -> None:
        if not self._changes:
            return
        async with self.lock("changes", bot_id):
            for key, date in list(self._changes.items()):
                if key[0] == bot_id:
                    await self.invalidate(bot_id, key[1], date)
                    if self._changes.get(key) == date:
                        del self._changes[key]

    async def retry_changes(self, bot_id: int) -> None:
        # A transient failure must not rely on a moderator opening a card before shutdown.
        for _ in range(2):
            try:
                await self.flush_changes(bot_id)
                return
            except (aiosqlite.Error, OSError, RuntimeError):
                continue
        logger.warning("Pending ban invalidations could not be saved")

    def change_pending(self, bot_id: int, user_id: int) -> bool:
        return (bot_id, user_id) in self._changes or (bot_id, None) in self._changes

    async def invalidate(self, bot_id: int, user_id: int | None, date: int | None = None) -> None:
        # A manual change can arrive while a ban request is still in flight.
        await self._write(
            """UPDATE ban_history SET superseded=1,
               state=CASE WHEN state='open' THEN 'external' ELSE state END
               WHERE chat_id=?1 AND bot_id=?2 AND (?3 IS NULL OR user_id=?3)
               AND (?4 IS NULL OR source_date<=?4) AND state IN ('open','banning','unbanning')""",
            bot_id, user_id, date,
        )

    async def begin(self, bot_id: int, user_id: int, message_id: int, name: str, source_date: int) -> int | None:
        # Called under the target's lock after checking the author's current status.
        await self.flush_changes(bot_id)
        prior = await self._read(
            "SELECT id,state,source_date FROM ban_history WHERE chat_id=? AND bot_id=? AND user_id=? AND message_id=?",
            bot_id, user_id, message_id,
        )
        if prior and (prior[0]["state"] != "failed" or prior[0]["source_date"] >= source_date):
            return None
        await self.invalidate(bot_id, user_id)
        if prior:
            # Only a newer Telegram edit after a definitive rejection can retry.
            ban_id = prior[0]["id"]
            changed = await self._write(
                """UPDATE ban_history SET source_date=?2, display_name=?3, created_at=?4,
                   state='banning', superseded=0
                   WHERE chat_id=?1 AND id=?5 AND state='failed' AND source_date<?2""",
                source_date, name, int(time.time()), ban_id,
            )
            return ban_id if changed is not None else None
        return await self._write(
            """INSERT OR IGNORE INTO ban_history
               (chat_id,bot_id,user_id,message_id,display_name,created_at,source_date,state)
               VALUES(?,?,?,?,?,?,?,'banning')""", bot_id, user_id, message_id, name, int(time.time()), source_date,
        )

    async def finish(self, ban_id: int, expected: str, result: str) -> None:
        await self._write(
            """UPDATE ban_history SET state=CASE WHEN superseded AND ?2='open' THEN 'external' ELSE ?2 END
               WHERE chat_id=?1 AND id=?3 AND state=?4""", result, ban_id, expected,
        )

    async def pending(self, bot_id: int) -> list[aiosqlite.Row]:
        return await self._read(
            "SELECT * FROM ban_history WHERE chat_id=? AND bot_id=? AND state='open' ORDER BY id DESC", bot_id,
        )

    async def is_open(self, bot_id: int, ban_id: int) -> bool:
        return bool(await self._read(
            "SELECT 1 FROM ban_history WHERE chat_id=? AND bot_id=? AND id=? AND state='open'", bot_id, ban_id,
        ))

    async def decide(self, ban_id: int, reviewer: int, grant: int, *, keep: bool) -> bool:
        # The grant sequence also rejects a removal followed by a new grant to the same ID.
        changed = await self._write(
            """UPDATE ban_history SET state=?2, reviewer_id=?3, reviewed_at=?4
               WHERE chat_id=?1 AND id=?5 AND state='open' AND (?6=0 OR EXISTS (
                   SELECT 1 FROM ban_moderators WHERE chat_id=?1 AND bot_id=ban_history.bot_id
                   AND user_id=?3 AND grant_id=?6
               ))""", "kept" if keep else "unbanning", reviewer, int(time.time()), ban_id, grant,
        )
        return changed is not None

    async def counts(self, bot_id: int) -> dict[str, int]:
        rows = await self._read(
            "SELECT state, COUNT(*) FROM ban_history WHERE chat_id=? AND bot_id=? GROUP BY state", bot_id,
        )
        return dict(rows)
