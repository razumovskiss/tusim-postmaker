from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar


Result = TypeVar("Result")


class OperationStopped(Exception):
    """The editor cancelled this operation. Bot shutdown uses CancelledError."""


class Operation:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stopped = False

    def stop(self) -> bool:
        if self._stopped or (self._task is not None and self._task.done()):
            return False
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
        return True

    def check_stopped(self) -> None:
        if self._stopped:
            raise OperationStopped

    async def run(self, start: Callable[[], Coroutine[Any, Any, Result]]) -> Result:
        self.check_stopped()
        self._task = asyncio.create_task(start())
        try:
            result = await self._task
        except (asyncio.CancelledError, Exception):
            parent = asyncio.current_task()
            if not self._stopped or (parent and parent.cancelling()):
                raise
            raise OperationStopped from None
        # A provider may swallow cancellation while finishing a request.
        if (parent := asyncio.current_task()) and parent.cancelling():
            raise asyncio.CancelledError
        self.check_stopped()
        return result


class ActiveOperations:
    """Only the editor's exact progress message can stop its current child task."""

    def __init__(self) -> None:
        self._running: dict[tuple[int, int], Operation] = {}

    @contextmanager
    def track(self, user_id: int, message_id: int) -> Iterator[Operation]:
        key = (user_id, message_id)
        operation = self._running[key] = Operation()
        try:
            yield operation
        finally:
            self._running.pop(key, None)

    def stop(self, user_id: int, message_id: int) -> bool:
        operation = self._running.get((user_id, message_id))
        return operation is not None and operation.stop()
