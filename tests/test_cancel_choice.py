import asyncio

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import (
    AnswerCallbackQuery, DeleteMessage, DeleteMessages, EditMessageReplyMarkup, EditMessageText, SendPhoto,
)

from test_draft_handlers import chat
from test_plain_input import TICKET, poster_state


pytestmark = pytest.mark.asyncio


def controls(menu):
    rows = menu.reply_markup.inline_keyboard
    cancel, = rows[-1]
    assert cancel.text == "❌ Отмена"
    return rows[0][0].callback_data, cancel.callback_data


async def test_cancel_one_message_keeps_both_posters_and_the_other_chooser(chat, database):
    chat.services.parser.parse.return_value.event_url = None
    await chat.send_poster(10)
    await chat.send_poster(11)
    await chat.send(2001, text=TICKET)
    first, menu = chat.outgoing[-1]
    select, cancel = controls(menu)
    await chat.send(2002, text=TICKET)
    second, other_menu = chat.outgoing[-1]
    before = [await poster_state(chat, mid).get_data() for mid in (10, 11)]
    chat.requests.clear()
    await database.set_editor(43, "Иркутск")
    chat.user["id"] = chat.message_fields["chat"]["id"] = 43
    await chat.click(first, cancel)
    assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    chat.user["id"] = chat.message_fields["chat"]["id"] = 42
    await chat.click(first, cancel)
    receipt, = [method for method in chat.requests if isinstance(method, EditMessageText)]
    assert receipt.message_id == first and receipt.reply_markup is None and "отменён" in receipt.text
    for action in (cancel, select):
        await chat.click(first, action)
        assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    chat.services.sources.fetch.assert_not_awaited()
    assert not any(isinstance(method, (DeleteMessage, DeleteMessages)) for method in chat.requests)
    assert before == [await poster_state(chat, mid).get_data() for mid in (10, 11)]
    await chat.click(second, controls(other_menu)[0])
    chat.services.sources.fetch.assert_awaited_once_with(TICKET)
    ids = (await poster_state(chat).get_data())["pending"]["workflow_message_ids"]
    assert 2002 in ids and 2001 not in ids


async def test_cancel_photo_choice_does_not_replace_or_start_a_poster(chat, database):
    async def reject_poster(method):
        if isinstance(method, SendPhoto):
            raise TelegramBadRequest(method, "wrong file identifier")

    chat.before_request.side_effect = reject_poster
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    await chat.click(chat.outgoing[-1][0], f"poster:{draft_id}")
    before = await database.get_draft(draft_id)
    await chat.send_poster(2001)
    menu_id, menu = chat.outgoing[-1]
    replace, cancel = controls(menu)
    await chat.click(menu_id, cancel)
    for action in (replace, "input:0"):
        await chat.click(menu_id, action)
        assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    assert await database.get_draft(draft_id) == before
    assert await poster_state(chat, 2001).get_state() is None
    assert chat.services.images.save_photo.await_count == 1


async def test_choice_is_consumed_before_telegram_acknowledges_cancellation(chat):
    chat.services.parser.parse.return_value.event_url = None
    await chat.send_poster(10)
    await chat.send_poster(11)
    await chat.send(2001, text=TICKET)
    menu_id, menu = chat.outgoing[-1]
    select, cancel = controls(menu)
    started, release = asyncio.Event(), asyncio.Event()

    async def lose_receipt(method):
        if isinstance(method, EditMessageText):
            started.set()
            await release.wait()
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = lose_receipt
    task = asyncio.create_task(chat.click(menu_id, cancel))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await chat.click(menu_id, select)
        assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    finally:
        release.set()
        await task
    chat.services.sources.fetch.assert_not_awaited()
    assert any(isinstance(method, AnswerCallbackQuery) and "отменён" in (method.text or "") for method in chat.requests)
    assert any(isinstance(method, EditMessageReplyMarkup) and method.message_id == menu_id
               and method.reply_markup is None for method in chat.requests)
