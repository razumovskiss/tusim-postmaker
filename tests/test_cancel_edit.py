import asyncio

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto
from aiogram.types import InlineKeyboardMarkup

from app.models import DraftStatus
from app.services.post_builder import PostBuilder
from test_draft_handlers import chat


pytestmark = pytest.mark.asyncio
CAPTION = "Артист\n\nИсправленный текст.\n\nБилеты здесь"
PHOTO = [{"file_id": "new", "file_unique_id": "new", "width": 1, "height": 1}]


def button(message, action):
    assert isinstance(message.reply_markup, InlineKeyboardMarkup)
    return next(b for row in message.reply_markup.inline_keyboard for b in row if b.callback_data == action)


async def cancel_prompt(chat, draft_id):
    prompt_id, prompt = chat.outgoing[-1]
    cancel = button(prompt, f"cancel_edit:{draft_id}")
    assert "отмен" in cancel.text.casefold()
    await chat.click(prompt_id, cancel.callback_data)
    return prompt_id


async def retry(chat, action):
    await chat.send(2010, text="/retry_preview")
    card_id, card = chat.outgoing[-1]
    await chat.click(card_id, button(card, action).callback_data)


async def test_cancel_only_the_current_edit_of_this_author_and_draft(chat, database, monkeypatch):
    cancel = database.cancel_draft_edit_prompt

    async def cancel_under_lock(draft_id, user_id, message_id):
        assert database.draft_lock(draft_id).locked()
        return await cancel(draft_id, user_id, message_id)

    monkeypatch.setattr(database, "cancel_draft_edit_prompt", cancel_under_lock)
    first, second = await chat.create_draft([10, 20]), await chat.create_draft([11, 21])
    await database.update_draft_caption(first.id, CAPTION)
    await chat.click(20, f"edit:{first.id}")
    old = chat.outgoing[-1][0]
    await chat.click(21, f"edit:{second.id}")
    other = chat.outgoing[-1][0]
    await chat.click(20, f"edit:{first.id}")
    current, prompt = chat.outgoing[-1]
    action = button(prompt, f"cancel_edit:{first.id}").callback_data
    await chat.click(old, action)
    await chat.click(other, action)
    chat.user["id"] = chat.message_fields["chat"]["id"] = 1
    await chat.click(current, action)
    chat.user["id"] = chat.message_fields["chat"]["id"] = 42
    assert await database.draft_for_edit_prompt(42, current) == first.id
    assert await database.draft_for_edit_prompt(42, other) == second.id
    await asyncio.gather(chat.click(current, action), chat.click(current, action))
    assert await database.draft_for_edit_prompt(42, current) is None
    assert await database.draft_for_edit_prompt(42, other) == second.id
    await chat.reply(2001, "Поздняя правка\n\nБилеты здесь", prompt_id=current)
    saved = await database.get_draft(first.id)
    assert saved.status == DraftStatus.READY and saved.caption_text == CAPTION
    assert 2001 not in saved.workflow_message_ids and current in saved.workflow_message_ids
    assert (await database.get_draft(second.id)).caption_text is None
    await chat.click(20, f"edit:{first.id}")
    revised = CAPTION.replace("Исправленный", "Обновлённый")
    await chat.reply(2002, revised)
    assert (await database.get_draft(first.id)).caption_text == revised


@pytest.mark.parametrize("manual", [True, False])
async def test_cancel_rejected_caption_preserves_pending_preview_across_restart(chat, database, manual):
    async def reject(method):
        if isinstance(method, SendPhoto):
            raise TelegramBadRequest(method, "caption entities are invalid")

    chat.before_request.side_effect = reject
    if manual:
        draft = await chat.create_draft([10, 20])
        await chat.click(20, f"edit:{draft.id}")
        await chat.send(2001, text=CAPTION)
    else:
        await chat.send_poster()
        await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    preview = (await database.get_draft(draft_id)).pending_preview
    assert preview.needs_correction and preview.manual == manual
    cancelled = await cancel_prompt(chat, draft_id)
    await database.close()
    await database.connect()
    await database.initialize()
    assert await database.draft_for_edit_prompt(42, cancelled) is None
    assert (await database.get_draft(draft_id)).pending_preview == preview
    chat.before_request.side_effect = None
    await retry(chat, f"edit:{draft_id}")
    corrected = CAPTION.replace("Исправленный", "Принятый")
    await chat.send(2011, text=corrected)
    saved = await database.get_draft(draft_id)
    assert saved.status == DraftStatus.READY and saved.caption_text == corrected
    assert chat.agent.generate_event_post.await_count == int(not manual)


@pytest.mark.parametrize("download_failure", [False, True])
async def test_cancel_poster_replacement_keeps_the_caption_and_allows_retry(chat, database, download_failure):
    async def reject(method):
        if isinstance(method, SendPhoto) and method.photo == "file":
            raise TelegramBadRequest(method, "wrong file identifier")

    chat.before_request.side_effect = reject
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    preview = (await database.get_draft(draft_id)).pending_preview
    assert preview.needs_photo
    await chat.click(chat.outgoing[-1][0], f"poster:{draft_id}")
    if download_failure:
        first = chat.outgoing[-1][0]
        chat.services.images.save_photo.side_effect = OSError("offline")
        await chat.send(2001, photo=PHOTO, reply_to_message={**chat.message_fields, "message_id": first})
        chat.services.images.save_photo.side_effect = None
        assert await database.draft_for_edit_prompt(42, first, photo=True) is None
    prompt = await cancel_prompt(chat, draft_id)
    assert await database.draft_for_edit_prompt(42, prompt, photo=True) is None
    assert (await database.get_draft(draft_id)).pending_preview == preview
    await retry(chat, f"poster:{draft_id}")
    remaining = chat.outgoing[-1][0]
    await chat.send(2011, photo=PHOTO)
    menu_id, menu = chat.outgoing[-1]
    await chat.click(menu_id, button(menu, f"input:{remaining}").callback_data)
    photo = chat.outgoing[-1][1]
    assert isinstance(photo, SendPhoto) and (photo.photo, photo.caption) == ("new", preview.text)
    assert (await database.get_draft(draft_id)).status == DraftStatus.READY
    chat.agent.generate_event_post.assert_awaited_once()


async def test_cancel_long_caption_invitation_keeps_retryable_generation(chat, database):
    chat.services.builder = PostBuilder(caption_limit=126)
    chat.agent.regenerate_description.return_value = chat.agent.generate_event_post.return_value
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    prompt = await cancel_prompt(chat, draft_id)
    assert await database.draft_for_edit_prompt(42, prompt) is None
    saved = await database.get_draft(draft_id)
    assert saved.status == DraftStatus.PENDING_GENERATION and saved.generation_request
    chat.services.builder = PostBuilder()
    await retry(chat, f"deliver:{draft_id}")
    assert (await database.get_draft(draft_id)).status == DraftStatus.READY


async def test_prompt_cancellation_is_conditional_on_author_message_and_open_status(chat, database):
    draft = await chat.create_draft([10, 20])
    async with database.draft_lock(draft.id):
        await database.remember_draft_edit_prompt(draft.id, 21)
        assert not await database.cancel_draft_edit_prompt(draft.id, 1, 21)
        assert not await database.cancel_draft_edit_prompt(draft.id, 42, 20)
        assert await database.cancel_draft_edit_prompt(draft.id, 42, 21)
        assert not await database.cancel_draft_edit_prompt(draft.id, 42, 21)
        await database.remember_draft_edit_prompt(draft.id, 22)
        await database.update_draft_status(draft.id, DraftStatus.DELETING)
        assert not await database.cancel_draft_edit_prompt(draft.id, 42, 22)
        await database.update_draft_status(draft.id, DraftStatus.VERIFIED)
        assert not await database.cancel_draft_edit_prompt(draft.id, 42, 22)
