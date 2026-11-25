import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.exceptions import TelegramRetryAfter, TelegramServerError
from aiogram.methods import GetUpdates, SendMessage

from app.bot.polling import PollingRetryAfterMiddleware


@pytest.mark.asyncio
async def test_repeated_limits_wait_before_each_retry():
    method = GetUpdates()
    events = []

    async def request(bot, actual_method):
        assert actual_method is method
        events.append("request")
        if len(events) == 1:
            raise TelegramRetryAfter(method, "limited", retry_after=5)
        if len(events) == 3:
            raise TelegramRetryAfter(method, "limited", retry_after=12)
        return []

    async def sleep(seconds):
        events.append(seconds)

    with patch("app.bot.polling.asyncio.sleep", side_effect=sleep):
        assert await PollingRetryAfterMiddleware()(request, None, method) == []
    assert events == ["request", 5, "request", 12, "request"]


@pytest.mark.asyncio
async def test_cancellation_interrupts_wait():
    method = GetUpdates()
    request = AsyncMock(side_effect=TelegramRetryAfter(method, "limited", retry_after=5))
    with patch("app.bot.polling.asyncio.sleep", side_effect=asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await PollingRetryAfterMiddleware()(request, None, method)
    assert request.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method,error_type", [
    (GetUpdates(), TelegramServerError),
    (SendMessage(chat_id=1, text="test"), TelegramRetryAfter),
])
async def test_other_errors_and_methods_keep_existing_handling(method, error_type):
    kwargs = {"retry_after": 5} if error_type is TelegramRetryAfter else {}
    request = AsyncMock(side_effect=error_type(method, "failure", **kwargs))
    with patch("app.bot.polling.asyncio.sleep", new_callable=AsyncMock) as sleep:
        with pytest.raises(error_type):
            await PollingRetryAfterMiddleware()(request, None, method)
    sleep.assert_not_awaited()
    assert request.await_count == 1
