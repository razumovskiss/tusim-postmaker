from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar


Result = TypeVar("Result")


class GenerationQueue:
    """Run generation jobs one at a time and release the slot on failure."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._counter_lock = asyncio.Lock()
        self._active_or_waiting = 0

    async def position(self) -> int:
        async with self._counter_lock:
            return self._active_or_waiting

    async def run(self, factory: Callable[[], Awaitable[Result]]) -> Result:
        async with self._counter_lock:
            self._active_or_waiting += 1
        try:
            async with self._lock:
                return await factory()
        finally:
            async with self._counter_lock:
                self._active_or_waiting -= 1
