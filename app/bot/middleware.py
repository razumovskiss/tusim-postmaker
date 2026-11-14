from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject


class AllowedUserMiddleware(BaseMiddleware):
    """Drop every update outside the one local editor's allowlist."""

    def __init__(self, allowed_user_id: int) -> None:
        self._allowed_user_id = allowed_user_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: Message | CallbackQuery,
        data: dict[str, Any],
    ) -> Any:
        if event.from_user is None or event.from_user.id != self._allowed_user_id:
            return None
        return await handler(event, data)
