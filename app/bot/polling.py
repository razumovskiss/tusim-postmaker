"""Respect Telegram's flood-control delay when polling for updates."""

import asyncio
import logging

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import GetUpdates

logger = logging.getLogger(__name__)


class PollingRetryAfterMiddleware(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        if not isinstance(method, GetUpdates):
            return await make_request(bot, method)
        while True:
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as error:
                logger.warning(
                    "Telegram limited GetUpdates; waiting %s seconds before retry",
                    error.retry_after,
                )
                await asyncio.sleep(error.retry_after)
