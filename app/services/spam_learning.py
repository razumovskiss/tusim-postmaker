"""Rebuild TG-Spam from trusted seeds and the current, scoped SQLite snapshot."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field

import aiosqlite

from app.db.spam_samples import SampleStore, normalize
from app.services.antispam import SpamChecker
from app.services.discussion_guard import DiscussionGuard
from app.services.spam_signals import REPORT_OR_DISCUSSION, offer_decision


logger = logging.getLogger(__name__)
ERRORS = (OSError, RuntimeError, ValueError, aiosqlite.Error)
HEALTH_INTERVAL = 5
RETRY_INTERVAL = 30


def _single_line(text: str) -> str:
    # Keep stored sample keys stable. Some pasted messages escape a line
    # break with a literal backslash, followed by whitespace.
    return " ".join(re.sub(r"\\(?=\s)", "", text).split())


@dataclass(frozen=True)
class Snapshot:
    checker: SpamChecker
    deadline: int | None
    ham: frozenset[str] = field(repr=False)
    learned_spam: bool

    def valid(self) -> bool:
        return (self.deadline is None or time.time() < self.deadline) and self.checker.alive()


class LearningFilter:
    def __init__(
        self, store: SampleStore, factory: Callable[[], AbstractAsyncContextManager[SpamChecker]],
    ):
        self.store = store
        self.guard = DiscussionGuard(store)
        self.factory = factory
        self.current: Snapshot | None = None
        self._process = AsyncExitStack()
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._next: int | None = None
        self._retry = False
        self._closing = False
        self._task: asyncio.Task | None = None

    async def start(self, stack: AsyncExitStack) -> bool:
        stack.push_async_callback(self.close)
        try:
            self._next = await self.store.purge()
            if self.store.chat_id is not None:
                await self._replace()
        except ERRORS:
            logger.error("Group moderation unavailable. Check SQLite and the local TG-Spam installation.")
            self._retry = self.store.chat_id is not None
            self._next = int(time.time()) + RETRY_INTERVAL
        self._task = asyncio.create_task(self._maintain())
        return self.current is not None

    async def close(self) -> None:
        self._closing = True
        self._wake.set()
        if self._task is not None:
            await self._task
        async with self._lock:
            self.current = None
            await self._process.aclose()

    async def _replace(self) -> None:
        # Never use the previous weights after a correction, removal or expiry.
        self.current = None
        await self._process.aclose()
        samples = await self.store.active()
        async with AsyncExitStack() as staging:
            checker = await staging.enter_async_context(self.factory())
            async with asyncio.timeout(30):
                for sample in samples:
                    await checker.learn(sample.label, _single_line(sample.text))
            snapshot = Snapshot(
                checker, samples[0].expires_at if samples else None,
                frozenset(_single_line(s.text) for s in samples if s.label == "ham"),
                any(s.label == "spam" for s in samples),
            )
            if not snapshot.valid():
                raise RuntimeError("Classifier unavailable or samples expired during reload")
            self._process = staging.pop_all()
            self.current = snapshot

    async def change(self, action: str, text: str) -> tuple[bool, bool]:
        """Return whether the durable label changed and whether the new filter is ready."""
        async with self._lock:
            if self._closing:
                raise RuntimeError("Training is closing")
            changed = await self.store.change(action, text)
            if changed or self.current is None or not self.current.valid():
                self._retry = True
                try:
                    self._next = await self.store.purge()
                    await self._replace()
                except ERRORS:
                    self.current = None
                    logger.warning("Training saved. Filter reload will be retried.")
                else:
                    self._retry = False
                finally:
                    # Wake after publishing the new deadline, not midway through a reload.
                    self._wake.set()
            return changed, self.current is not None

    async def expire(self) -> None:
        async with self._lock:
            self._next = await self.store.purge()
            if self.store.chat_id is not None and not self._closing and (
                self._retry or self.current is None or not self.current.valid()
            ):
                self._retry = True
                await self._replace()
                self._retry = False
                logger.info("Group moderation ready after classifier reload")

    async def _maintain(self) -> None:
        while not self._closing:
            self._wake.clear()
            delay = RETRY_INTERVAL if self._retry else (HEALTH_INTERVAL if self.current else 60)
            if self._next is not None and not self._retry:
                delay = min(delay, max(0, self._next - time.time()))
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                inactive = self.current is not None and not self.current.valid()
                if self._retry or inactive or (self._next is not None and time.time() >= self._next):
                    if inactive and not self.current.checker.alive():
                        logger.warning("Local TG-Spam exited. Reloading classifier and active samples.")
                    try:
                        await self.expire()
                    except ERRORS:
                        logger.warning("Classifier or sample refresh failed. Retrying shortly.")
                        self._next = int(time.time()) + RETRY_INTERVAL

    def revision(self) -> Snapshot | None:
        return self.current if self.current and self.current.valid() else None

    async def __call__(
        self, text: str, author: int | None = None, message: int | None = None, crosspost: bool = False,
    ) -> bool:
        snapshot = self.current
        if not snapshot or not snapshot.valid():
            return False
        # Preserve the classifier's existing case and punctuation features.
        text = _single_line(text)
        normalized = normalize(text)
        scoped = author is not None and message is not None
        early = scoped and await self.guard.early(author, message)
        self.guard.stats.early += int(early)
        if normalized in snapshot.ham:
            return False
        # A reported scam can look almost identical to the owner's sample.
        if snapshot.learned_spam and REPORT_OR_DISCUSSION.search(normalized):
            return False
        repeated = scoped and self.guard.repeated(normalized, author)
        self.guard.stats.repeats += int(repeated)
        self.guard.stats.crossposts += int(crosspost)
        matched = offer_decision(normalized)
        if matched is None:
            matched = await snapshot.checker(text)
            if not matched and scoped:
                matched = await self.guard.classify(text, normalized, early or repeated, crosspost=crosspost)
        return bool(matched and self.current is snapshot and snapshot.valid())
