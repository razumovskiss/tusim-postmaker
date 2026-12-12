import asyncio
from unittest.mock import Mock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, DeleteMessages, EditMessageCaption, EditMessageText, SendMessage, SendPhoto

from app.agent.client import AgentResponseError
from app.bot.states import EventStates
from app.models import DraftStatus
from app.services.post_builder import PostBuilder
from app.services.source_events import SourceEvent, SourceFetchError
from test_draft_handlers import chat
from test_plain_input import poster_state


pytestmark = pytest.mark.asyncio


def cancel_button(method):
    assert method.reply_markup
    button, = [b for row in method.reply_markup.inline_keyboard for b in row if b.text == "❌ Отмена"]
    return button.callback_data


@pytest.mark.parametrize("stage", [
    "url", "artist", "date", "time", "venue", "address", "save", "sessions", "promo", "reschedule", "retry",
])
async def test_cancel_at_each_poster_question(chat, stage, venue_service):
    chat.services.venues = venue_service
    chat.services.images.delete_photo = Mock()
    await chat.send_poster(8)
    other = await poster_state(chat, 8).get_data()
    parsed = chat.services.parser.parse.return_value
    if stage == "url":
        parsed.event_url = None
    elif stage == "time":
        parsed.time_needs_confirmation = True
    elif stage == "save":
        parsed.venue = None
        parsed.unknown_venue_name = "Зал"
    elif stage == "sessions":
        chat.services.sources.fetch.return_value = [
            SourceEvent(provider="qtickets", source_url=parsed.event_url, time=t) for t in ("17:00", "20:00")
        ]
    elif stage == "retry":
        parsed.artist = None
        parsed.event_url = "https://qtickets.ru/event/test"
        chat.services.sources.fetch.side_effect = SourceFetchError("timeout")
    await chat.send_poster()
    if stage == "save":
        await chat.send(2001, text="Ленина, 1")
    if stage in {"artist", "date", "venue", "address", "promo", "reschedule"}:
        await chat.click(chat.outgoing[-1][0], "source:edit:" + stage)
    if stage in {"date", "time", "address", "promo", "reschedule", "url"}:
        previous, prompt = chat.outgoing[-1]
        assert cancel_button(prompt) == "source:cancel"
        await chat.send(2002, text="???")
        await chat.click(previous, "source:cancel")
        assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    mid, question = chat.outgoing[-1]
    assert cancel_button(question) == "source:cancel"
    state = poster_state(chat)
    assert await state.get_state() != EventStates.waiting_source_confirmation.state
    ids = set((await state.get_data())["pending"]["workflow_message_ids"])
    await chat.click(mid, "source:cancel")
    assert not await state.get_data()
    assert await poster_state(chat, 8).get_data() == other
    removed = {i for call in chat.requests if isinstance(call, DeleteMessages) for i in call.message_ids}
    assert removed == ids - {mid}
    chat.services.images.delete_photo.assert_called_once()
    assert await chat.database.open_request_ids(42) == [8]
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.parametrize("stage", ["photo", "lookup", "model", "shorten", "queue", "retry", "regen"])
async def test_stop_active_work_without_waiting_for_it(chat, database, stage):
    started, release = asyncio.Event(), asyncio.Event()
    chat.services.images.delete_photo = Mock()
    queued = None
    draft = None

    async def slow(*args, **kwargs):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            if stage != "model":
                raise
            # A late result must not continue through to preview delivery.
        return chat.agent.generate_event_post.return_value

    if stage == "regen":
        draft = await chat.create_draft([10, 20])
        await database.update_draft_status(draft.id, DraftStatus.READY)
        chat.agent.regenerate_description.side_effect = slow
        job = chat.click(20, f"regen:{draft.id}")
    elif stage in {"photo", "lookup"}:
        service = chat.services.images.save_photo if stage == "photo" else chat.services.sources.fetch
        service.side_effect = slow
        job = chat.send_poster()
    else:
        await chat.send_poster()
        if stage == "queue":
            queued = asyncio.create_task(chat.services.queue.run(release.wait))
            await asyncio.sleep(0)
        elif stage == "retry":
            chat.agent.generate_event_post.side_effect = AgentResponseError("offline")
            await chat.click(chat.outgoing[-1][0], "source:confirm")
        if stage in {"model", "shorten"}:
            chat.services.builder = PostBuilder(caption_limit=126)
        if stage == "shorten":
            chat.agent.regenerate_description.side_effect = slow
        else:
            chat.agent.generate_event_post.side_effect = slow
        mid, card = chat.outgoing[-1]
        job = chat.click(mid, card.reply_markup.inline_keyboard[0][0].callback_data)
    task = asyncio.create_task(job)
    try:
        async with asyncio.timeout(4):
            if queued:
                while await chat.services.queue.position() < 2:
                    await asyncio.sleep(0.01)
            else:
                await started.wait()
            mid, status = chat.outgoing[-1]
            action = cancel_button(status)
            assert action == "work:cancel"
            chat.user["id"] = chat.message_fields["chat"]["id"] = 1
            await chat.click(mid, action)
            chat.user["id"] = chat.message_fields["chat"]["id"] = 42
            assert not task.done()
            await chat.click(mid, action)
            await task
            await chat.click(mid, action)
            assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
            if queued:
                assert await chat.services.queue.position() == 1
                chat.agent.generate_event_post.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(task, *([queued] if queued else []), return_exceptions=True)
    assert not any(isinstance(method, (SendPhoto, EditMessageCaption)) for method in chat.requests)
    assert await chat.services.queue.position() == 0
    assert await database.open_request_ids(42) == []
    assert await database.pending_deliveries(42) == []
    if stage == "model":
        chat.agent.regenerate_description.assert_not_awaited()
    if draft:
        saved = await database.get_draft(draft.id)
        assert saved.description == draft.description and saved.status == DraftStatus.READY
    else:
        row = await (await database.connection.execute("SELECT COUNT(*) FROM drafts")).fetchone()
        assert row[0] == 0
        if stage != "photo":
            chat.services.images.delete_photo.assert_called_once()


async def test_cancel_after_failed_first_card_disables_retry(chat):
    chat.services.images.delete_photo = Mock()
    async def reject_card(method):
        if isinstance(method, SendMessage) and method.text.startswith("Нашёл данные"):
            raise TelegramNetworkError(method, "offline")
    chat.before_request.side_effect = reject_card
    await chat.send_poster()
    mid, notice = chat.outgoing[-1]
    assert "/retry_request" in notice.text
    await chat.click(mid, cancel_button(notice))
    await chat.send(2010, text="/retry_request")
    assert "Нет карточки" in chat.outgoing[-1][1].text
    assert not await poster_state(chat).get_data()
    assert any(isinstance(call, EditMessageText) and call.message_id == mid for call in chat.requests)


async def test_cancel_replacement_during_download_retains_the_original_snapshot(chat, database):
    async def reject(method):
        if isinstance(method, SendPhoto):
            raise TelegramBadRequest(method, "wrong file identifier")

    chat.before_request.side_effect = reject
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    original = await database.get_draft(draft_id)
    await chat.click(chat.outgoing[-1][0], f"poster:{draft_id}")
    invitation_id = chat.outgoing[-1][0]
    started = asyncio.Event()

    async def download(*_):
        started.set()
        await asyncio.Event().wait()

    chat.services.images.save_photo.side_effect = download
    async with asyncio.timeout(4):
        task = asyncio.create_task(chat.send_poster(2001, reply_to_message={
            **chat.message_fields, "message_id": invitation_id,
        }))
        await started.wait()
        mid, status = chat.outgoing[-1]
        await chat.click(mid, cancel_button(status))
        await task
    assert await database.draft_for_edit_prompt(42, invitation_id, photo=True) is None
    saved = await database.get_draft(draft_id)
    assert saved.pending_preview == original.pending_preview
    assert saved.image_file_id == original.image_file_id


@pytest.mark.parametrize("retry", [True, False])
async def test_pending_delivery_cancel_cannot_delete_a_later_preview(chat, database, retry):
    async def interrupt(method):
        if isinstance(method, SendPhoto):
            raise TelegramNetworkError(method, "offline")
    chat.before_request.side_effect = interrupt
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    old, notice = chat.outgoing[-1]
    (draft_id, _), = await database.pending_deliveries(42)
    cancel = notice.reply_markup.inline_keyboard[-1][0]
    assert "Отмена" in cancel.text
    chat.before_request.side_effect = None
    if retry:
        await chat.send(2001, text="/retry_preview")
        current = chat.outgoing[-1][0]
        await chat.click(old, cancel.callback_data)
        assert (await database.get_draft(draft_id)).status == DraftStatus.PENDING_DELIVERY
        await chat.click(current, f"deliver:{draft_id}")
        await chat.click(old, cancel.callback_data)
        assert (await database.get_draft(draft_id)).status == DraftStatus.READY
    else:
        await chat.click(old, cancel.callback_data)
        assert await database.get_draft(draft_id) is None
        chat.services.images.delete_photo.assert_called_once()


@pytest.mark.parametrize("fallback_sent", [True, False])
async def test_progress_cancel_recovers_after_a_failed_receipt(chat, database, fallback_sent):
    started = asyncio.Event()

    async def lookup(_):
        started.set()
        await asyncio.Event().wait()

    async def offline(method):
        if isinstance(method, EditMessageText) or (not fallback_sent and isinstance(method, (DeleteMessages, SendMessage))):
            raise TelegramNetworkError(method, "offline")

    chat.services.sources.fetch.side_effect = lookup
    async with asyncio.timeout(4):
        task = asyncio.create_task(chat.send_poster())
        await started.wait()
        mid, status = chat.outgoing[-1]
        chat.before_request.side_effect = offline
        await chat.click(mid, cancel_button(status))
        await task
    assert await poster_state(chat).get_state() == EventStates.cancelling.state
    chat.before_request.side_effect = None
    if fallback_sent:
        retry_id, retry = chat.outgoing[-1]
        assert retry_id != mid
        await chat.click(retry_id, retry.reply_markup.inline_keyboard[0][0].callback_data)
        assert any(isinstance(c, DeleteMessages) and mid in c.message_ids for c in chat.requests)
    else:
        await chat.click(mid, cancel_button(status))
    assert not await poster_state(chat).get_data()
    assert not await database.open_request_ids(42)
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.parametrize("stage", ["retry", "regen"])
async def test_rejected_status_keeps_the_previous_draft_action(chat, database, stage):
    if stage == "retry":
        chat.agent.generate_event_post.side_effect = AgentResponseError("offline")
        await chat.send_poster()
        await chat.click(chat.outgoing[-1][0], "source:confirm")
        (draft_id, _), = await database.pending_deliveries(42)
        mid, card = chat.outgoing[-1]
        action = card.reply_markup.inline_keyboard[0][0].callback_data
        chat.agent.generate_event_post.side_effect = None
    else:
        draft = await chat.create_draft([10, 20])
        draft_id, mid, action = draft.id, 20, f"regen:{draft.id}"
        await database.update_draft_status(draft_id, DraftStatus.READY)
    original = await database.get_draft(draft_id)

    async def offline(method):
        if isinstance(method, SendMessage):
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = offline
    await chat.click(mid, action)
    assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    assert await database.get_draft(draft_id) == original
    chat.before_request.side_effect = None
    await chat.click(mid, action)
    assert (await database.get_draft(draft_id)).status == DraftStatus.READY


async def test_generation_cancellation_persists_before_telegram_cleanup(chat, database):
    started = asyncio.Event()

    async def generate(*_):
        started.set()
        await asyncio.Event().wait()

    async def reject_cleanup(method):
        if isinstance(method, DeleteMessages):
            assert await database.pending_deletions(42)
            raise TelegramNetworkError(method, "offline")

    chat.agent.generate_event_post.side_effect = generate
    chat.before_request.side_effect = reject_cleanup
    await chat.send_poster()
    async with asyncio.timeout(4):
        task = asyncio.create_task(chat.click(chat.outgoing[-1][0], "source:confirm"))
        await started.wait()
        mid, status = chat.outgoing[-1]
        await chat.click(mid, cancel_button(status))
        await task
    await database.close()
    await database.connect()
    await database.initialize()
    assert not await database.pending_deliveries(42)
    (draft_id, _), = await database.pending_deletions(42)
    chat.before_request.side_effect = None
    await chat.send(2002, text="/retry_delete")
    mid, card = chat.outgoing[-1]
    await chat.click(mid, card.reply_markup.inline_keyboard[0][0].callback_data)
    assert not await database.get_draft(draft_id)
    assert not any(isinstance(call, SendPhoto) for call in chat.requests)
