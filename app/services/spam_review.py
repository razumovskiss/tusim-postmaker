"""Spend one durable quota slot before each external review, including failures."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import aiosqlite

from app.db.spam_samples import SampleStore

DAILY_LIMIT = 100


class SpamReview:
    def __init__(self, store: SampleStore, classify: Callable[[str], Awaitable[bool | None]]):
        self.store = store
        self.classify = classify
        self.capacity = asyncio.Semaphore(2)
        self.calls = self.matches = self.errors = self.skipped = 0

    async def reserve(self) -> bool:
        day = (int(time.time()) + 3 * 3600) // 86400
        db = self.store.database.connection
        async with db.execute(
            """INSERT INTO luna_usage(bot_id, day, used) VALUES (?, ?, 1)
               ON CONFLICT(bot_id, day) DO UPDATE SET used=used+1 WHERE used < ?""",
            (self.store.bot_id, day, DAILY_LIMIT),
        ) as cursor:
            reserved = cursor.rowcount == 1
        await db.commit()
        return reserved

    async def check(self, text: str) -> bool:
        if self.capacity.locked() or len(text) > 4096:
            self.skipped += 1
            return False
        async with self.capacity:
            try:
                if not await self.reserve():
                    self.skipped += 1
                    return False
            except aiosqlite.Error:
                self.errors += 1
                return False
            self.calls += 1
            result = await self.classify(text)
            self.errors += int(result is None)
            self.matches += int(result is True)
            return result is True

    def summary(self) -> str:
        return (
            f"\nLuna запросов: {self.calls}, срабатываний: {self.matches}"
            f"\nLuna ошибок: {self.errors}, пропусков по лимитам: {self.skipped}"
            f"\nЛимит Luna: {DAILY_LIMIT} запросов в сутки по Москве"
        )
