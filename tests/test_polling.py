import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from aiogram.exceptions import TelegramRetryAfter, TelegramServerError
from aiogram.methods import GetUpdates, SendMessage
from pydantic import SecretStr

from app import main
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


@pytest.mark.asyncio
@pytest.mark.parametrize("polling_fails", [False, True])
@pytest.mark.parametrize("antispam_chat_id", [None, -42])
async def test_startup_installs_polling_retry_and_closes_resources(
    monkeypatch, tmp_path, polling_fails, antispam_chat_id,
):
    settings = SimpleNamespace(
        telegram_bot_token=SecretStr("123:test"), database_path=tmp_path / "drafts.db",
        allowed_telegram_user_id=72, antispam_chat_id=antispam_chat_id,
        venues_seed_path=tmp_path / "venues.json", template_path=tmp_path / "template.json",
        images_dir=tmp_path / "images", default_time="19:00", caption_limit=1024,
    )
    bot = SimpleNamespace(id=123, session=SimpleNamespace(middleware=Mock(), close=AsyncMock()), delete_webhook=AsyncMock())
    database = main.Database(settings.database_path)
    database.clear_request_prompts = AsyncMock(wraps=database.clear_request_prompts)
    database.close = AsyncMock(wraps=database.close)
    dispatcher = SimpleNamespace(include_router=Mock(), resolve_used_update_types=lambda: ["message"], start_polling=AsyncMock())
    if polling_fails:
        dispatcher.start_polling.side_effect = RuntimeError("polling failed")
    monkeypatch.setattr(main, "Settings", lambda: settings)
    monkeypatch.setattr(main, "configure_logging", lambda _: None)
    monkeypatch.setattr(main, "Bot", lambda **kwargs: bot)
    monkeypatch.setattr(main, "Database", lambda _: database)
    monkeypatch.setattr(main, "VenueService", lambda *args: SimpleNamespace(initialize=AsyncMock()))
    monkeypatch.setattr(main, "Dispatcher", lambda **kwargs: dispatcher)
    monkeypatch.setattr(main, "build_router", Mock())
    monkeypatch.setattr(main, "create_agent", Mock())
    runtime = MagicMock()
    runtime.return_value.__aenter__.return_value = SimpleNamespace(port=1, password="test", alive=lambda: True)
    moderation_router = Mock()
    monkeypatch.setattr(main, "antispam_runtime", runtime)
    monkeypatch.setattr(main, "build_moderation_router", moderation_router)
    checker_factory = Mock(wraps=main.SpamChecker)
    monkeypatch.setattr(main, "SpamChecker", checker_factory)

    if polling_fails:
        with pytest.raises(RuntimeError, match="polling failed"):
            await main.run()
    else:
        await main.run()

    bot.session.middleware.assert_called_once()
    assert isinstance(bot.session.middleware.call_args.args[0], PollingRetryAfterMiddleware)
    database.clear_request_prompts.assert_awaited_once()
    dispatcher.start_polling.assert_awaited_once_with(bot, allowed_updates=["message"])
    database.close.assert_awaited_once()
    bot.session.close.assert_awaited_once()
    if antispam_chat_id is None:
        runtime.assert_not_called()
        moderation_router.assert_not_called()
    else:
        runtime.return_value.__aexit__.assert_awaited_once()
        chat_id, owner, checker, journal = moderation_router.call_args.args
        assert journal.chat_id == chat_id and journal.database is database
        assert (chat_id, owner) == (antispam_chat_id, settings.allowed_telegram_user_id)
        assert checker.current is None
        assert checker_factory.call_args.args[0].closed
