"""Dispatcher checks for the existing editor boundary and owner-only commands."""

from unittest.mock import AsyncMock

import pytest

from app.bot.states import EventStates
from test_draft_handlers import chat


pytestmark = pytest.mark.asyncio
FORWARD = {"type": "hidden_user", "sender_user_name": "Guest", "date": 1700000000}


@pytest.mark.parametrize("fields", [
    {"forward_origin": FORWARD},
    {"via_bot": {"id": 810, "first_name": "Helper", "is_bot": True}},
    {"sender_chat": {"id": -200, "type": "channel"}},
    {"business_connection_id": "unrelated"},
    {"chat": {"id": 42, "type": "private"}},
    {"chat": {"id": -100, "type": "supergroup"}},
    {"from": {"id": 1, "first_name": "Other", "is_bot": True}},
])
async def test_indirect_messages_cannot_manage_editors_or_start_template_capture(chat, database, fields):
    chat.user["id"] = chat.message_fields["chat"]["id"] = 1
    await chat.send(7, text="/editor_add 83 Москва", **fields)
    await chat.send(8, text="/editor_remove 42", **fields)
    await chat.send(9, text="/setup_template", **fields)
    assert await database.editor_city(83) is None
    assert await database.editor_city(42) == "Иркутск"
    assert not chat.requests


async def test_caption_cannot_be_an_owner_command(chat, database):
    chat.user["id"] = chat.message_fields["chat"]["id"] = 1
    await chat.send(7, caption="/editor_add 83 Москва")
    await chat.send(8, caption="/setup_template")
    assert await database.editor_city(83) is None
    assert not chat.requests


@pytest.mark.parametrize("invalid", ["8_3", "+83", "８３", "083", "0", "-83", str(2**52)])
async def test_editor_grant_requires_a_plain_positive_telegram_id(chat, database, invalid):
    chat.user["id"] = chat.message_fields["chat"]["id"] = 1
    before = await database.list_editors()
    await chat.send(7, text=f"/editor_add {invalid} Москва")
    assert await database.list_editors() == before


async def test_direct_owner_commands_and_forwarded_template_still_work(chat, database):
    chat.user["id"] = chat.message_fields["chat"]["id"] = 1
    chat.services.templates.capture = AsyncMock(return_value=chat.services.templates.load.return_value)
    await chat.send(7, text="/editor_add 83 Москва")
    assert await database.editor_city(83) == "Москва"
    await chat.send(8, text="/editor_remove 83")
    assert await database.editor_city(83) is None
    await chat.send(9, text="/setup_template")
    await chat.send(10, text="Пост для шаблона", forward_origin=FORWARD)
    chat.services.templates.capture.assert_awaited_once()


async def test_editor_cannot_capture_a_template_even_with_residual_state(chat):
    state = chat.dispatcher.fsm.get_context(chat.bot, chat_id=42, user_id=42)
    await state.set_state(EventStates.waiting_template)
    chat.services.templates.capture = AsyncMock(return_value=chat.services.templates.load.return_value)
    await chat.send(9, text="Изменённый шаблон", forward_origin=FORWARD)
    chat.services.templates.capture.assert_not_awaited()


async def test_cross_chat_and_revoked_editor_actions_are_ignored(chat, database):
    await chat.send_poster()
    card = chat.outgoing[-1][0]
    chat.requests.clear()
    await chat.click(card, "source:cancel", chat={"id": 99, "type": "private"})
    await chat.send(93, chat={"id": 99, "type": "private"}, text="/start")
    assert not chat.requests
    await database.set_editor(42, None)
    await chat.click(card, "source:cancel")
    await chat.send(94, text="/start")
    await chat.send(95, text="/editor_add 42 Иркутск")
    assert not chat.requests
    assert await database.editor_city(42) is None
