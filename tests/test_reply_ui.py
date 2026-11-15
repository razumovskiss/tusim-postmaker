from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import ForceReply, ReplyKeyboardRemove

from app.bot.handlers import _answer_for_event, _answer_for_pending
from app.bot.keyboards import source_confirmation_keyboard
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
