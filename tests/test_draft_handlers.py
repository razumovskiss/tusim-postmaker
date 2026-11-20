import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, DeleteMessages, EditMessageCaption, EditMessageReplyMarkup, SendMessage, SendPhoto
from aiogram.types import ForceReply, Message, Update

from app.agent.schemas import AgentResult
from app.bot.handlers import build_router
from app.models import DraftStatus, ParsedCaption, PendingEvent, TemplateData, Venue
from app.services.generation_queue import GenerationQueue
from app.services.post_builder import PostBuilder
from app.services.source_events import SourceEvent


class DraftChat:
    def __init__(self, database, tmp_path, monkeypatch):
        self.user = {"id": 42, "is_bot": False, "first_name": "Редактор"}
        self.message_fields = {"chat": {"id": 42, "type": "private"}, "date": datetime.now(timezone.utc)}
        self.requests, self.outgoing = [], []
        self.database = database
        self.bot = Bot(token="123:test")
        self.dispatcher = Dispatcher()
        self.before_request = AsyncMock()
        result = AgentResult(artist=None, description="Тестовое описание.", age_restriction=None, extra_info=None, warnings=[])
        self.agent = SimpleNamespace(
            generate_event_post=AsyncMock(return_value=result),
            regenerate_description=AsyncMock(return_value=result.model_copy(update={"description": "Другой вариант."})),
        )
        services = SimpleNamespace(
            database=database, agent=self.agent, queue=GenerationQueue(), builder=PostBuilder(),
            settings=SimpleNamespace(allowed_telegram_user_id=1, caption_limit=1024, root_dir=tmp_path),
            templates=SimpleNamespace(
                load=AsyncMock(return_value=TemplateData(captured_at=datetime.now(timezone.utc))),
                is_configured=AsyncMock(return_value=True),
            ),
            images=SimpleNamespace(save_photo=AsyncMock(return_value=tmp_path / "poster.jpg")),
            parser=SimpleNamespace(parse=AsyncMock(return_value=ParsedCaption(
                raw_caption="", artist="Артист", date="21 ноября", event_url="https://example.com/event",
                venue=Venue(key="club", name="Клуб", address="Улица, 1"),
            ))),
            sources=SimpleNamespace(fetch=AsyncMock(return_value=[SourceEvent(
                provider="afisha", source_url="https://example.com/event", title="Концерт",
            )])),
            enrichment=SimpleNamespace(apply=AsyncMock(side_effect=lambda event, source: event.model_copy(
                update={"source_enriched": True},
            ))),
        )
        self.dispatcher.include_router(build_router(services))
        monkeypatch.setattr(self.bot.session, "make_request", self.make_request)
        self.update_id = 0

    async def make_request(self, bot, method, **kwargs):
        self.requests.append(method)
        await self.before_request(method)
        if isinstance(method, (SendMessage, SendPhoto)):
            message_id = 1000 + len(self.outgoing)
            self.outgoing.append((message_id, method))
            return Message.model_validate(
                {**self.message_fields, "message_id": message_id}, context={"bot": bot},
            )
        return True

    async def feed(self, **fields):
        self.update_id += 1
        await self.dispatcher.feed_update(self.bot, Update.model_validate({"update_id": self.update_id, **fields}))

    async def send(self, message_id, **fields):
        await self.feed(message={**self.message_fields, "message_id": message_id, "from": self.user, **fields})

    async def click(self, message_id, data):
        await self.feed(callback_query={
            "id": str(self.update_id), "from": self.user, "chat_instance": "private",
            "message": {**self.message_fields, "message_id": message_id}, "data": data,
        })

    async def create_draft(self, message_ids, *, date="21 ноября"):
        pending = PendingEvent(
            telegram_user_id=42, telegram_message_id=message_ids[0], artist="Артист",
            date=date, event_url="https://example.com/event", venue_name="Клуб", venue_address="Улица, 1",
            photo_file_id="file", local_image_path="poster.jpg", workflow_message_ids=message_ids,
        )
        return await self.database.create_draft(pending, description="Описание!", age_restriction=None, extra_info=None, warnings=[])


@pytest_asyncio.fixture
async def chat(database, tmp_path, monkeypatch):
    await database.set_editor(42, "Иркутск")
    result = DraftChat(database, tmp_path, monkeypatch)
    yield result
    await result.dispatcher.storage.close()
    await result.bot.session.close()


@pytest.mark.asyncio
async def test_initial_and_regenerated_headers_use_city_at_intake(chat, database):
    photo = [{"file_id": "file", "file_unique_id": "unique", "width": 1, "height": 1}]
    await chat.send(10, photo=photo)
    card_id, _ = chat.outgoing[-1]
    await database.set_editor(42, "Москва")

    await chat.click(card_id, "source:confirm")
    preview_id, preview = chat.outgoing[-1]
    assert isinstance(preview, SendPhoto)
    assert preview.caption.splitlines()[0] == "АРТИСТ В ИРКУТСКЕ!"
    button = preview.reply_markup.inline_keyboard[1][0]
    _, draft_id = button.callback_data.split(":", 1)
    assert (await database.get_draft(draft_id)).city == "Иркутск"
    assert chat.agent.generate_event_post.call_args.args[0].event.city == "Иркутск"

    await chat.click(preview_id, button.callback_data)
    regen, = [request for request in chat.requests if isinstance(request, EditMessageCaption)]
    assert regen.caption.splitlines()[0] == "АРТИСТ В ИРКУТСКЕ!"
    assert "Другой вариант!" in regen.caption
    assert chat.agent.regenerate_description.call_args.args[0].event.city == "Иркутск"

    await chat.send(11, photo=photo)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    _, newer_preview = chat.outgoing[-1]
    assert newer_preview.caption.splitlines()[0] == "АРТИСТ — МОСКВА!"


@pytest.mark.asyncio
async def test_edit_reply_updates_the_draft_named_by_its_prompt(chat, database):
    draft_a = await chat.create_draft([10, 20])
    draft_b = await chat.create_draft([11, 21])

    await chat.click(20, f"edit:{draft_a.id}")
    prompt_a, invitation = chat.outgoing[-1]
    assert isinstance(invitation.reply_markup, ForceReply)
    await chat.click(21, f"edit:{draft_b.id}")
    prompt_b, _ = chat.outgoing[-1]

    await chat.send(22, text="Правка первого", reply_to_message={
        **chat.message_fields, "message_id": prompt_a,
    })
    preview_id, preview = chat.outgoing[-2]
    notice_id, notice = chat.outgoing[-1]
    assert isinstance(preview, SendPhoto)
    assert preview.caption == "Правка первого"
    assert isinstance(notice, SendMessage)
    updated_a = await database.get_draft(draft_a.id)
    untouched_b = await database.get_draft(draft_b.id)
    assert updated_a.caption_text == "Правка первого"
    assert updated_a.workflow_message_ids == [10, 20, prompt_a, 22, preview_id, notice_id]
    assert untouched_b.caption_text is None
    assert untouched_b.workflow_message_ids == [11, 21, prompt_b]
    assert await database.draft_for_edit_prompt(42, prompt_b) == draft_b.id


@pytest.mark.asyncio
@pytest.mark.parametrize("old_preview", [False, True])
async def test_regeneration_uses_latest_manual_facts_from_either_preview(chat, database, old_preview):
    draft = await chat.create_draft([10, 20], date="1 декабря")
    template = TemplateData(captured_at=datetime.now(timezone.utc))
    original = PostBuilder().build(draft, template).text
    manual = original.replace("1 декабря", "9 декабря").replace("19:00", "20:15").replace("Клуб", "Новый зал")
    await chat.click(20, f"edit:{draft.id}")
    await chat.send(22, text=manual, reply_to_message={
        **chat.message_fields, "message_id": chat.outgoing[-1][0],
    })
    manual_id, preview = chat.outgoing[-1]
    assert isinstance(preview, SendPhoto)
    assert preview.caption == manual

    clicked_id = 20 if old_preview else manual_id
    await chat.click(clicked_id, f"regen:{draft.id}")
    edit, = [method for method in chat.requests if isinstance(method, EditMessageCaption)]
    assert edit.message_id == clicked_id
    assert edit.caption == manual.replace(" Описание!", " Другой вариант!")
    request = chat.agent.regenerate_description.call_args.args[0]
    assert (request.event.date, request.event.time, request.event.venue_name) == ("9 декабря", "20:15", "Новый зал")
    assert request.previous_description == "Описание!"
    stored = await database.get_draft(draft.id)
    assert stored.caption_text == edit.caption

    second_result = chat.agent.regenerate_description.return_value.model_copy(update={"description": "Ещё вариант."})
    chat.agent.regenerate_description.return_value = second_result
    await chat.click(clicked_id, f"regen:{draft.id}")
    assert chat.agent.regenerate_description.call_args.args[0].event.date == "9 декабря"
    assert (await database.get_draft(draft.id)).caption_text == manual.replace(" Описание!", " Ещё вариант!")


@pytest.mark.asyncio
async def test_freeform_caption_disables_regeneration_even_from_old_preview(chat, database):
    draft = await chat.create_draft([10, 20], date="1 декабря")
    await chat.click(20, f"edit:{draft.id}")
    caption = "Концерт в новом зале\nВстречаемся 9 декабря."
    await chat.send(22, text=caption, reply_to_message={
        **chat.message_fields, "message_id": chat.outgoing[-1][0],
    })
    _, preview = chat.outgoing[-2]
    _, notice = chat.outgoing[-1]
    actions = [button.callback_data for row in preview.reply_markup.inline_keyboard for button in row]
    assert f"regen:{draft.id}" not in actions
    assert "не удалось надёжно выделить описание" in notice.text

    await chat.click(20, f"regen:{draft.id}")
    answer = chat.requests[-1]
    assert isinstance(answer, AnswerCallbackQuery) and answer.show_alert and answer.text == notice.text
    chat.agent.regenerate_description.assert_not_awaited()
    assert not any(isinstance(method, EditMessageCaption) for method in chat.requests)
    assert (await database.get_draft(draft.id)).caption_text == caption


@pytest.mark.asyncio
async def test_simultaneous_verification_keeps_first_chosen_preview(chat, database):
    draft = await chat.create_draft([10, 20, 21])
    deleting = asyncio.Event()
    release = asyncio.Event()

    async def pause_deletion(method):
        if isinstance(method, DeleteMessages):
            deleting.set()
            await release.wait()

    chat.before_request.side_effect = pause_deletion
    first = asyncio.create_task(chat.click(20, f"verify:{draft.id}"))
    second = None
    try:
        await asyncio.wait_for(deleting.wait(), 2)
        assert (await database.get_draft(draft.id)).verified_message_id == 20
        second = asyncio.create_task(chat.click(21, f"verify:{draft.id}"))
        await asyncio.sleep(0)
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second else []))

    await chat.click(20, f"verify:{draft.id}")
    deletions = [request.message_ids for request in chat.requests if isinstance(request, DeleteMessages)]
    edits = [request.message_id for request in chat.requests if isinstance(request, EditMessageReplyMarkup)]
    assert deletions == [[10, 21]]
    assert edits == [20]
    stored = await database.get_draft(draft.id)
    assert stored.status is DraftStatus.VERIFIED
    assert stored.verified_message_id == 20
