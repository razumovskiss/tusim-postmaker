from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery, DeleteMessages, EditMessageReplyMarkup, EditMessageText, SendMessage
from aiogram.types import InlineKeyboardMarkup, Message, Update

from app.bot.handlers import _answer_for_event, _answer_for_pending, _store_pending, build_router
from app.bot.keyboards import question_keyboard, source_confirmation_keyboard
from app.bot.states import EventStates
from app.models import PendingEvent
from app.services.active_operations import ActiveOperations
from app.services.image_service import ImageService
from app.services.source_events import SourceEvent, SourceSessionUnavailable


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["question", "confirmation", "status"])
async def test_reply_ui_and_prompt_routing(kind):
    pending = PendingEvent(
        telegram_user_id=1, telegram_message_id=10,
        photo_file_id="poster", local_image_path="poster.jpg",
    )
    calls = []
    async def send(text, **kwargs):
        calls.append(("send", kwargs.get("reply_markup")))
        return sent
    sent = SimpleNamespace(message_id=20, edit_reply_markup=AsyncMock(
        side_effect=AssertionError("Buttons must be included in the initial send")
    ))
    message = SimpleNamespace(answer=AsyncMock(side_effect=send))
    database = SimpleNamespace(remember_prompt=AsyncMock())
    state = SimpleNamespace(update_data=AsyncMock())
    keyboard = source_confirmation_keyboard()
    if kind == "status":
        await _answer_for_event(message, pending, "Обрабатываю…")
    else:
        kwargs = {"reply_markup": keyboard} if kind == "confirmation" else {}
        await _answer_for_pending(message, database, state, pending, "Проверка", **kwargs)
        database.remember_prompt.assert_awaited_once_with(1, 20, 10)
    assert pending.workflow_message_ids == [20]
    if kind == "confirmation":
        assert calls == [("send", question_keyboard(keyboard))]
    elif kind == "question":
        assert calls[0][1].inline_keyboard[-1][0].callback_data == "source:cancel"
    else:
        assert calls == [("send", None)]
    sent.edit_reply_markup.assert_not_awaited()
    message.answer.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "expired", "rate_limit", "network", "edit"])
async def test_cancel_removes_only_selected_request_and_rejects_old_card(database, monkeypatch, tmp_path, failure):
    owner = 1
    bot = Bot(token="123:test")
    dispatcher = Dispatcher()
    dispatcher.include_router(build_router(SimpleNamespace(
        settings=SimpleNamespace(allowed_telegram_user_id=owner), database=database,
        images=ImageService(tmp_path),
    )))
    requests = []
    many_ids = list(range(40, 141)) if failure in {"rate_limit", "network"} else []
    failed = False

    async def make_request(bot, method, **kwargs):
        nonlocal failed
        requests.append(method)
        if isinstance(method, DeleteMessages):
            if failure == "expired" and 10 in method.message_ids:
                raise TelegramBadRequest(method, "message can't be deleted")
            if 140 in method.message_ids and not failed:
                failed = True
                if failure == "rate_limit":
                    raise TelegramRetryAfter(method, "slow down", retry_after=5)
                if failure == "network":
                    raise TelegramNetworkError(method, "offline")
        if failure == "edit" and isinstance(method, EditMessageText) and not failed:
            failed = True
            raise TelegramNetworkError(method, "offline")
        return True
    monkeypatch.setattr(bot.session, "make_request", make_request)
    for request_id, card_id in [(10, 20), (11, 21)]:
        image = tmp_path / f"{request_id}.jpg"
        image.write_bytes(b"poster")
        state = dispatcher.fsm.get_context(bot, chat_id=owner, user_id=owner, destiny=f"poster:{request_id}")
        pending = PendingEvent(
            telegram_user_id=owner, telegram_message_id=request_id, photo_file_id="file", local_image_path=str(image),
            workflow_message_ids=[request_id, card_id - 2, card_id, *(many_ids if request_id == 10 else [])],
        )
        await _store_pending(state, pending)
        await state.set_state(EventStates.waiting_source_confirmation)
        await state.update_data(prompt_message_id=card_id)
        await database.remember_prompt(owner, card_id, request_id)

    user = {"id": owner, "is_bot": False, "first_name": "Тест"}
    message = {"message_id": 20, "chat": {"id": owner, "type": "private"}, "date": datetime.now(timezone.utc)}
    button, = source_confirmation_keyboard().inline_keyboard[-1]
    callback = {"id": "cb", "from": user, "chat_instance": "private", "message": message, "data": button.callback_data}

    def update(number, **kwargs):
        return Update.model_validate({"update_id": number, **kwargs}, context={"bot": bot})

    await dispatcher.feed_update(bot, update(1, callback_query=callback))
    assert not (tmp_path / "10.jpg").exists()
    assert (tmp_path / "11.jpg").read_bytes() == b"poster"
    first = dispatcher.fsm.get_context(bot, chat_id=owner, user_id=owner, destiny="poster:10")
    edit, = [m for m in requests if isinstance(m, EditMessageText)]
    assert edit.text.splitlines()[0] == "отменена реализация поста"
    removed = [m.message_ids for m in requests if isinstance(m, DeleteMessages)]
    if failure in {"rate_limit", "network", "edit"}:
        assert await first.get_state() == EventStates.cancelling.state
        assert await database.request_for_prompt(owner, 20) == 10
        if failure != "edit":
            assert edit.reply_markup.inline_keyboard[0][0].text == "Повторить очистку"
            if failure == "rate_limit":
                assert "5 сек." in edit.text
            assert removed == [[10, 18, *many_ids[:98]], many_ids[98:]]
        requests.clear()
        await dispatcher.feed_update(bot, update(2, callback_query={**callback, "data": "source:confirm"}))
        assert len(requests) == 1 and isinstance(requests[0], AnswerCallbackQuery) and requests[0].show_alert
        requests.clear()
        await dispatcher.feed_update(bot, update(3, callback_query=callback))
        assert [m.message_ids for m in requests if isinstance(m, DeleteMessages)] == ([many_ids[98:]] if many_ids else [])
        edit, = [m for m in requests if isinstance(m, EditMessageText)]
    elif failure == "expired":
        assert removed == [[10, 18], [10], [18]]
        assert "не дал удалить" in edit.text
    else:
        assert removed == [[10, 18]]
    assert edit.reply_markup is None
    assert await database.request_for_prompt(owner, 20) is None
    assert await database.request_for_prompt(owner, 21) == 11
    assert await first.get_state() is None and await first.get_data() == {}
    assert await state.get_state() == EventStates.waiting_source_confirmation.state
    requests.clear()
    await dispatcher.feed_update(bot, update(4, callback_query={**callback, "data": "source:confirm"}))
    assert len(requests) == 1 and isinstance(requests[0], AnswerCallbackQuery) and requests[0].show_alert
    await dispatcher.feed_update(bot, update(5, message={**message, "message_id": 22, "from": user, "text": "/start"}))
    assert isinstance(requests[-1], SendMessage)
    assert requests[-1].reply_markup is None
    await dispatcher.storage.close()
    await bot.session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("click", ["source:pick:0", "source:change_url"])
async def test_stale_session_waits_for_an_explicit_choice(database, monkeypatch, click):
    bot = Bot(token="123:test")
    dispatcher = Dispatcher()
    alternative = SourceEvent(
        provider="afisha", source_url="https://afisha.ru/concert/test/", date="12 ноября", time="21:00",
        session_key=("/concert/test", "12-11-2026"),
    )
    fetch = AsyncMock(side_effect=SourceSessionUnavailable([alternative]))
    enrich = AsyncMock(side_effect=lambda pending, source: pending.model_copy(update={"date": source.date}))
    advance = AsyncMock()
    monkeypatch.setattr("app.bot.handlers._advance_or_generate", advance)
    dispatcher.include_router(build_router(SimpleNamespace(
        settings=SimpleNamespace(allowed_telegram_user_id=1), database=database,
        sources=SimpleNamespace(fetch=fetch), enrichment=SimpleNamespace(apply=enrich), operations=ActiveOperations(),
        templates=SimpleNamespace(is_configured=AsyncMock(return_value=True)),
        images=SimpleNamespace(save_photo=AsyncMock(return_value="poster.jpg")),
        parser=SimpleNamespace(parse=AsyncMock(return_value=SimpleNamespace(
            raw_caption="", date=None, time="19:00", time_explicit=False, venue=None, artist=None,
            unknown_venue_name=None, event_url=alternative.source_url + "?priorityDates=stale",
        ))),
    )))
    user = {"id": 1, "is_bot": False, "first_name": "Тест"}
    chat_message = {"chat": {"id": 1, "type": "private"}, "date": datetime.now(timezone.utc)}
    sent_methods = []

    async def make_request(bot, method, **kwargs):
        sent_methods.append(method)
        if isinstance(method, SendMessage):
            return bot_message(len(sent_methods) + 100)
        return True

    def bot_message(message_id):
        return Message.model_validate({**chat_message, "message_id": message_id}, context={"bot": bot})

    monkeypatch.setattr(bot.session, "make_request", make_request)
    await dispatcher.feed_update(bot, Update.model_validate({
        "update_id": 1, "message": {**chat_message, "message_id": 10, "from": user,
                                   "photo": [{"file_id": "file", "file_unique_id": "unique", "width": 1, "height": 1}]},
    }))
    enrich.assert_not_awaited()
    advance.assert_not_awaited()
    card, = [method for method in sent_methods
             if isinstance(method, SendMessage) and isinstance(method.reply_markup, InlineKeyboardMarkup)
             and method.reply_markup.inline_keyboard[0][0].callback_data.startswith("source:pick:")]
    assert not any(isinstance(method, EditMessageReplyMarkup) for method in sent_methods)
    state = dispatcher.fsm.get_context(bot, chat_id=1, user_id=1, destiny="poster:10")
    card_id = (await state.get_data())["prompt_message_id"]
    assert await database.request_for_prompt(1, card_id) == 10
    assert [button.callback_data for row in card.reply_markup.inline_keyboard for button in row][:2] == [
        "source:pick:0", "source:change_url",
    ]
    await dispatcher.feed_update(bot, Update.model_validate({
        "update_id": 2, "callback_query": {"id": "cb", "from": user, "chat_instance": "private",
                                           "message": {**chat_message, "message_id": card_id}, "data": click},
    }))
    enrich.assert_not_awaited()
    advance.assert_not_awaited()
    assert await state.get_state() == EventStates.waiting_url.state
    prompt = [method for method in sent_methods if isinstance(method, SendMessage)][-1]
    assert "Пришли ссылку" in prompt.text
    await dispatcher.storage.close()
    await bot.session.close()
