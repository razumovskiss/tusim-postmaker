from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, DeleteMessages, EditMessageText, SendMessage
from aiogram.types import ForceReply, ReplyKeyboardRemove, Update

from app.bot.handlers import _answer_for_event, _answer_for_pending, _store_pending, build_router
from app.bot.keyboards import source_confirmation_keyboard
from app.bot.states import EventStates
from app.models import PendingEvent


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["question", "confirmation", "status"])
async def test_reply_ui_and_prompt_routing(kind):
    pending = PendingEvent(
        telegram_user_id=1, telegram_message_id=10,
        photo_file_id="poster", local_image_path="poster.jpg",
    )
    calls = []
    async def send(text, **kwargs):
        calls.append(("send", kwargs["reply_markup"]))
        return sent
    async def edit(**kwargs):
        calls.append(("edit", kwargs["reply_markup"]))
    sent = SimpleNamespace(message_id=20, edit_reply_markup=AsyncMock(side_effect=edit))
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
    assert isinstance(calls[0][1], ForceReply if kind == "question" else ReplyKeyboardRemove)
    if kind == "confirmation":
        assert calls[1] == ("edit", keyboard)
    else:
        sent.edit_reply_markup.assert_not_awaited()
    message.answer.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("expired_message", [False, True])
async def test_cancel_removes_only_selected_request_and_rejects_old_card(database, monkeypatch, expired_message):
    owner = 1
    bot = Bot(token="123:test")
    dispatcher = Dispatcher()
    dispatcher.include_router(build_router(SimpleNamespace(
        settings=SimpleNamespace(allowed_telegram_user_id=owner), database=database,
    )))
    requests = []
    async def make_request(bot, method, **kwargs):
        requests.append(method)
        if expired_message and isinstance(method, DeleteMessages) and 10 in method.message_ids:
            raise TelegramBadRequest(method, "message can't be deleted")
        return True
    monkeypatch.setattr(bot.session, "make_request", make_request)
    for request_id, card_id in [(10, 20), (11, 21)]:
        state = dispatcher.fsm.get_context(bot, chat_id=owner, user_id=owner, destiny=f"poster:{request_id}")
        pending = PendingEvent(
            telegram_user_id=owner, telegram_message_id=request_id, photo_file_id="file", local_image_path="poster.jpg",
            workflow_message_ids=[request_id, card_id - 2, card_id],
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
    edit, = [m for m in requests if isinstance(m, EditMessageText)]
    assert edit.text == "отменена реализация поста" and edit.reply_markup is None
    removed = [m.message_ids for m in requests if isinstance(m, DeleteMessages)]
    assert removed == ([[10, 18], [10], [18]] if expired_message else [[10, 18]])
    assert bool([m for m in requests if isinstance(m, SendMessage)]) is expired_message
    assert await database.request_for_prompt(owner, 20) is None
    assert await database.request_for_prompt(owner, 21) == 11
    first = dispatcher.fsm.get_context(bot, chat_id=owner, user_id=owner, destiny="poster:10")
    assert await first.get_state() is None and await first.get_data() == {}
    assert await state.get_state() == EventStates.waiting_source_confirmation.state
    requests.clear()
    await dispatcher.feed_update(bot, update(2, callback_query={**callback, "data": "source:confirm"}))
    assert len(requests) == 1 and isinstance(requests[0], AnswerCallbackQuery) and requests[0].show_alert
    await dispatcher.feed_update(bot, update(3, message={**message, "message_id": 22, "from": user, "text": "/start"}))
    assert isinstance(requests[-1], SendMessage)
    assert requests[-1].reply_markup.input_field_placeholder == "Сообщение - ссылка+фотка"
    await dispatcher.storage.close()
    await bot.session.close()
