from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from app.bot.handlers import build_router, _pending, _store_pending
from app.bot.states import EventStates
from app.models import PendingEvent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial_date,text,date,time,fields,confirmation",
    [
        ("22 ноября", "19:00", "22 ноября", "19:00", ["time"], True),
        ("22 ноября", "23 ноября", "23 ноября", "20:00", ["date"], True),
        ("22 ноября", "23 ноября 18:30", "23 ноября", "18:30", ["date", "time"], True),
        (None, "19:00", None, "19:00", ["time"], False),
        ("22 ноября", "не знаю", "22 ноября", "20:00", [], False),
    ],
)
async def test_schedule_correction(initial_date, text, date, time, fields, confirmation):
    services = SimpleNamespace(
        settings=SimpleNamespace(allowed_telegram_user_id=1),
        database=SimpleNamespace(remember_prompt=AsyncMock()),
    )
    router = build_router(services)
    receive = next(h.callback for h in router.message.handlers if h.callback.__name__ == "receive_date")
    storage = MemoryStorage()
    state = FSMContext(storage, StorageKey(bot_id=1, chat_id=1, user_id=1))
    await state.set_state(EventStates.waiting_date)
    await _store_pending(state, PendingEvent(
        telegram_user_id=1, telegram_message_id=10, photo_file_id="poster",
        local_image_path="poster.jpg", artist="Артист", date=initial_date,
        time="20:00", venue_name="Клуб", venue_address="Улица, 1",
        event_url="https://example.com/event", source_enriched=True,
    ))
    message = SimpleNamespace(
        text=text, message_id=11,
        answer=AsyncMock(return_value=SimpleNamespace(message_id=12, edit_reply_markup=AsyncMock())),
    )
    await receive(message, state)
    result = await _pending(state)
    assert (result.date, result.time, result.user_fields) == (date, time, fields)
    expected_state = EventStates.waiting_source_confirmation if confirmation else EventStates.waiting_date
    assert await state.get_state() == expected_state.state
    if confirmation:
        response = message.answer.call_args.args[0]
        assert date in response and time in response
    if initial_date is None:
        assert message.answer.call_args.args[0] == "Какая дата мероприятия?"
        # A subsequent date must not undo the already supplied time.
        message.text = "24 ноября"
        await receive(message, state)
        result = await _pending(state)
        assert (result.date, result.time) == ("24 ноября", "19:00")
    await storage.close()
