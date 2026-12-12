import asyncio
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, SendMessage, SendPhoto
from aiogram.types import InlineKeyboardMarkup

from app.bot.handlers import START_TEXT
from app.bot.states import EventStates
from app.models import DraftStatus
from test_draft_handlers import chat


pytestmark = pytest.mark.asyncio
TICKET = "https://qtickets.ru/event/test?utm_source=abc"


def poster_state(chat, poster=10):
    return chat.dispatcher.fsm.get_context(chat.bot, chat_id=42, user_id=42, destiny=f"poster:{poster}")


def choice(menu, text):
    assert isinstance(menu.reply_markup, InlineKeyboardMarkup)
    return next(row[0].callback_data for row in menu.reply_markup.inline_keyboard if text in row[0].text)


@pytest.mark.parametrize("concurrent", [False, True])
async def test_link_sent_before_the_first_question_is_retained(chat, concurrent):
    chat.services.parser.parse.return_value.event_url = None
    loading, release = asyncio.Event(), asyncio.Event()

    async def download(*_):
        loading.set()
        await release.wait()
        return "poster.jpg"

    chat.services.images.save_photo.side_effect = download
    poster = asyncio.create_task(chat.send_poster())
    await asyncio.wait_for(loading.wait(), 2)
    if not concurrent:
        release.set()
        await poster
    link = asyncio.create_task(chat.send(11, text=TICKET))
    try:
        if concurrent:
            await asyncio.wait_for(chat.send(12, text="/retry_preview"), 2)
    finally:
        release.set()
        await asyncio.gather(poster, link)
    chat.services.sources.fetch.assert_awaited_once_with(TICKET)
    data = await poster_state(chat).get_data()
    assert data["pending"]["event_url"] == TICKET
    assert {10, 11} <= set(data["pending"]["workflow_message_ids"])
    assert 12 not in data["pending"]["workflow_message_ids"]


async def test_clean_link_selects_only_between_open_link_questions(chat):
    await chat.send_poster(9)
    await chat.click(chat.outgoing[-1][0], "source:edit:artist")
    chat.services.parser.parse.return_value.event_url = None
    await chat.send_poster(10)
    await chat.send_poster(11)
    chat.services.sources.fetch.reset_mock()
    await chat.send(12, text=TICKET)
    menu_id, menu = chat.outgoing[-1]
    assert len(menu.reply_markup.inline_keyboard) == 3
    assert menu.reply_markup.inline_keyboard[-1][0].callback_data == "input:cancel"
    await chat.click(menu_id, choice(menu, "Ссылка"))
    chat.services.sources.fetch.assert_awaited_once_with(TICKET)
    assert await poster_state(chat, 11).get_state() == EventStates.waiting_url.state
    assert await poster_state(chat, 9).get_state() == EventStates.waiting_artist.state


async def test_two_fast_poster_link_pairs_ignore_photos_sent_after_the_link(chat):
    chat.services.parser.parse.return_value.event_url = None
    # Both uploads finished before the first link's route lookup.
    await chat.send_poster(10)
    await chat.send_poster(12)
    await chat.send(11, text=TICKET)
    chat.services.sources.fetch.assert_awaited_once_with(TICKET)
    assert (await poster_state(chat, 10).get_data())["pending"]["event_url"] == TICKET
    assert await poster_state(chat, 12).get_state() == EventStates.waiting_url.state
    other = "https://example.qtickets.events/123456-other"
    await chat.send(13, text=other)
    assert (await poster_state(chat, 12).get_data())["pending"]["event_url"] == other


async def test_early_link_does_not_override_a_repeated_prompt_or_another_field(chat):
    await chat.send_poster(9)
    await chat.click(chat.outgoing[-1][0], "source:edit:artist")
    chat.services.sources.fetch.reset_mock()
    await chat.send(2001, text=TICKET)
    assert await poster_state(chat, 9).get_state() == EventStates.waiting_artist.state
    chat.services.parser.parse.return_value.event_url = None
    await chat.send_poster(10)
    await chat.reply(2002, "не ссылка")
    await chat.send(11, text=TICKET)
    chat.services.sources.fetch.assert_not_awaited()
    assert await poster_state(chat, 10).get_state() == EventStates.waiting_url.state


@pytest.mark.parametrize("original", ["/start", "Твой город: Иркутск.\n\n" + START_TEXT, "Пришли исправленный пост целиком."])
async def test_linked_poster_can_quote_start_but_not_a_stale_edit(chat, original):
    chat.services.parser.parse.return_value.event_url = TICKET
    await chat.send_poster(2001, caption=TICKET, reply_to_message={
        **chat.message_fields, "message_id": 8, "text": original,
        "from": {"id": chat.bot.id, "is_bot": True, "first_name": "Бот"},
    })
    if original.startswith("Пришли"):
        chat.services.sources.fetch.assert_not_awaited()
        assert "устарел" in chat.outgoing[-1][1].text
    else:
        chat.services.sources.fetch.assert_awaited_once_with(TICKET)
        assert await poster_state(chat, 2001).get_state() == EventStates.waiting_source_confirmation.state


async def test_plain_link_and_correction_do_not_need_replies(chat):
    chat.services.parser.parse.return_value.event_url = None
    await chat.send_poster()
    _, prompt = chat.outgoing[-1]
    assert prompt.reply_markup.inline_keyboard[-1][0].callback_data == "source:cancel"
    url = "https://qtickets.ru/event/test?utm_source=abc"
    await chat.send(2001, text="Билеты", entities=[
        {"type": "text_link", "offset": 0, "length": 6, "url": url},
    ])
    await chat.click(chat.outgoing[-1][0], "source:edit:date")
    await chat.send(2002, text="24 ноября 18:30")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    _, photo = chat.outgoing[-1]
    assert isinstance(photo, SendPhoto)
    assert "24 ноября" in photo.caption and "18:30" in photo.caption
    assert [entity.url for entity in photo.caption_entities if entity.type == "text_link"] == [url, url]
    for _, method in chat.outgoing:
        assert method.reply_markup is None or isinstance(method.reply_markup, InlineKeyboardMarkup)
        assert method.reply_parameters is None and method.reply_to_message_id is None


async def test_plain_edit_after_restart_ignores_commands_and_a_stale_invitation(chat, database):
    draft = await chat.create_draft([10, 20])
    await chat.click(20, f"edit:{draft.id}")
    old_prompt = chat.outgoing[-1][0]
    await chat.click(20, f"edit:{draft.id}")
    await database.close()
    await database.connect()
    await database.initialize()
    await chat.send(2001, text="/retry_preview")
    await chat.reply(2002, "Старый пост\n\nБилеты здесь", prompt_id=old_prompt)
    assert (await database.get_draft(draft.id)).caption_text is None
    caption = "Новый пост\n\nБилеты здесь"
    await chat.send(2003, text=caption)
    updated = await database.get_draft(draft.id)
    assert updated.caption_text == caption and 2003 in updated.workflow_message_ids
    assert {2001, 2002}.isdisjoint(updated.workflow_message_ids)


async def test_template_setup_has_priority_over_an_open_question(chat):
    chat.user["id"] = chat.message_fields["chat"]["id"] = 1
    chat.services.templates.capture = AsyncMock(return_value=chat.services.templates.load.return_value)
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:edit:date")
    await chat.send(2001, text="/setup_template")
    await chat.send(2002, text="Пост для шаблона")
    chat.services.templates.capture.assert_awaited_once()
    context = chat.dispatcher.fsm.get_context(chat.bot, chat_id=1, user_id=1, destiny="poster:10")
    assert await context.get_state() == EventStates.waiting_date.state
    await chat.send(2003, text="25 ноября")
    assert (await context.get_data())["pending"]["date"] == "25 ноября"


@pytest.mark.parametrize("choose_edit", [True, False])
async def test_choose_between_edit_and_question_once(chat, database, choose_edit):
    draft = await chat.create_draft([11, 21])
    await chat.click(21, f"edit:{draft.id}")
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:edit:date")
    caption = "Новый пост\n\nБилеты здесь"
    await chat.send(2001, text=caption if choose_edit else "20 февраля 20:15")
    menu_id, menu = chat.outgoing[-1]
    action = choice(menu, "пост" if choose_edit else "Дата")
    assert 2001 not in (await database.get_draft(draft.id)).workflow_message_ids
    assert 2001 not in (await poster_state(chat).get_data())["pending"]["workflow_message_ids"]
    await chat.click(menu_id, action)
    updated = await database.get_draft(draft.id)
    state = await poster_state(chat).get_data()
    assert updated.caption_text == (caption if choose_edit else None)
    assert state["pending"]["date"] == ("21 ноября" if choose_edit else "20 февраля")
    assert (2001 in updated.workflow_message_ids) == choose_edit
    assert (2001 in state["pending"]["workflow_message_ids"]) != choose_edit
    assert any(isinstance(m, DeleteMessage) and m.message_id == menu_id for m in chat.requests)
    await chat.click(menu_id, action)
    assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert


async def test_legacy_draft_without_a_poster_id_can_share_a_chooser_with_a_question(chat, database):
    draft = await chat.create_draft([10, 20])
    await database.connection.execute("UPDATE drafts SET telegram_message_id=NULL WHERE id=?", (draft.id,))
    await database.connection.commit()
    await chat.click(20, f"edit:{draft.id}")
    await chat.send_poster(11)
    await chat.click(chat.outgoing[-1][0], "source:edit:promo")
    await chat.send(2001, text="HELLO")
    mid, menu = chat.outgoing[-1]
    await chat.click(mid, choice(menu, "Промокод"))
    assert "Промокод: HELLO" in chat.outgoing[-1][1].text
    assert (await database.get_draft(draft.id)).caption_text is None


async def test_chooser_cannot_redirect_an_old_message_to_a_new_question(chat):
    chat.services.parser.parse.return_value.event_url = None
    await chat.send_poster()
    old_prompt = chat.outgoing[-1][0]
    await chat.send_poster(11)
    await chat.send(2001, text="https://qtickets.ru/event/test")
    menu_id, menu = chat.outgoing[-1]
    action = choice(menu, "Ссылка")
    await chat.reply(2002, "нужна другая ссылка", prompt_id=old_prompt)
    await chat.click(menu_id, action)
    assert not chat.services.sources.fetch.await_count
    assert await poster_state(chat).get_state() == EventStates.waiting_url.state
    assert await poster_state(chat, 11).get_state() == EventStates.waiting_url.state


async def test_chooser_and_plain_text_are_scoped_to_the_editor(chat, database):
    await database.set_editor(43, "Иркутск")
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:edit:date")
    await chat.send_poster(11)
    await chat.click(chat.outgoing[-1][0], "source:edit:artist")
    await chat.send(2001, text="25 ноября")
    menu_id, menu = chat.outgoing[-1]
    action = choice(menu, "Дата")
    chat.user["id"] = chat.message_fields["chat"]["id"] = 43
    await chat.click(menu_id, action)
    assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    await chat.send(2002, text="25 ноября")
    assert (await poster_state(chat).get_data())["pending"]["date"] == "21 ноября"
    chat.user["id"] = chat.message_fields["chat"]["id"] = 42
    await chat.click(menu_id, action)
    assert (await poster_state(chat).get_data())["pending"]["date"] == "25 ноября"


@pytest.mark.parametrize("choose_edit", [True, False])
async def test_failed_chooser_removal_is_tracked_for_cleanup(chat, database, choose_edit):
    draft = await chat.create_draft([11, 21])
    await chat.click(21, f"edit:{draft.id}")
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:edit:date")
    await chat.send(2001, text="Новый пост\n\nБилеты здесь" if choose_edit else "25 ноября")
    menu_id, menu = chat.outgoing[-1]

    async def fail_delete(method):
        if isinstance(method, DeleteMessage):
            raise TelegramNetworkError(method, "offline")
    chat.before_request.side_effect = fail_delete
    await chat.click(menu_id, choice(menu, "пост" if choose_edit else "Дата"))
    assert (menu_id in (await database.get_draft(draft.id)).workflow_message_ids) == choose_edit
    assert (menu_id in (await poster_state(chat).get_data())["pending"]["workflow_message_ids"]) != choose_edit


async def test_old_input_and_two_racing_corrections_cannot_change_the_next_field(chat):
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:edit:date")
    prompt = chat.outgoing[-1][0]
    await chat.send(prompt - 1, text="25 ноября")
    assert (await poster_state(chat).get_data())["pending"]["date"] == "21 ноября"
    await asyncio.gather(chat.send(2001, text="24 ноября"), chat.send(2002, text="22 ноября"))
    assert await poster_state(chat).get_state() == EventStates.waiting_source_confirmation.state
    workflow = (await poster_state(chat).get_data())["pending"]["workflow_message_ids"]
    assert len({2001, 2002}.intersection(workflow)) == 1


@pytest.mark.parametrize("posters", [1, 2])
async def test_plain_retry_for_a_failed_initial_card(chat, posters):
    edit = await chat.create_draft([8, 9])
    await chat.click(9, f"edit:{edit.id}")
    await chat.send_poster(7)
    await chat.click(chat.outgoing[-1][0], "source:edit:artist")

    async def fail_card(method):
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, InlineKeyboardMarkup):
            raise TelegramNetworkError(method, "offline")
    chat.before_request.side_effect = fail_card
    for index in range(posters):
        await chat.send_poster(10 + index)
    chat.before_request.side_effect = None
    await chat.send(2001, text="/retry_request")
    if posters == 2:
        menu_id, menu = chat.outgoing[-1]
        await chat.click(menu_id, choice(menu, "Карточка"))
        assert (await poster_state(chat, 11).get_data())["card_retry"]
    assert await poster_state(chat).get_state() == EventStates.waiting_source_confirmation.state
    assert not (await poster_state(chat).get_data())["card_retry"]
    assert await poster_state(chat, 7).get_state() == EventStates.waiting_artist.state
    assert 2001 not in (await chat.database.get_draft(edit.id)).workflow_message_ids


@pytest.mark.parametrize("new_poster", [True, False])
async def test_plain_photo_does_not_silently_replace_a_pending_draft(chat, database, new_poster):
    async def reject_file(method):
        if isinstance(method, SendPhoto) and method.photo == "file":
            raise TelegramBadRequest(method, "wrong file identifier")
    chat.before_request.side_effect = reject_file
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    await chat.click(chat.outgoing[-1][0], f"poster:{draft_id}")
    await chat.send_poster(2001, caption="https://qtickets.ru/event/another")
    assert await poster_state(chat, 2001).get_state() == EventStates.waiting_source_confirmation.state
    await chat.send(2002, photo=[{"file_id": "new", "file_unique_id": "new", "width": 1, "height": 1}])
    menu_id, menu = chat.outgoing[-1]
    await chat.click(menu_id, choice(menu, "Новая афиша" if new_poster else "Заменить"))
    draft = await database.get_draft(draft_id)
    assert (draft.status == DraftStatus.READY) != new_poster
    assert (draft.image_file_id == "new") != new_poster
    assert (2002 in draft.workflow_message_ids) != new_poster
    assert bool(await poster_state(chat, 2002).get_state()) == new_poster
