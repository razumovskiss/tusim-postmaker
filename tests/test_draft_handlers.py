import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, DeleteMessages, EditMessageCaption, EditMessageReplyMarkup, SendMessage, SendPhoto
from aiogram.types import ForceReply, Message, Update

from app.agent.schemas import AgentResult
from app.bot.handlers import DELIVERY_RETRY_TEXT, build_router
from app.models import DraftStatus, ParsedCaption, PendingEvent, RichFragment, StoredEntity, TemplateData, Venue
from app.services.entities import utf16_length
from app.services.generation_queue import GenerationQueue
from app.services.event_enrichment import EventEnrichmentService
from app.services.post_builder import PostBuilder
from app.services.source_events import SourceEvent, parse_event_page


class DraftChat:
    def __init__(self, database, tmp_path, monkeypatch, valid_description):
        self.user = {"id": 42, "is_bot": False, "first_name": "Редактор"}
        self.message_fields = {"chat": {"id": 42, "type": "private"}, "date": datetime.now(timezone.utc)}
        self.requests, self.outgoing = [], []
        self.database = database
        self.bot = Bot(token="123:test")
        self.dispatcher = Dispatcher()
        self.before_request = AsyncMock()
        result = AgentResult(artist=None, description=valid_description, age_restriction=None, extra_info=None, warnings=[])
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
        self.services = services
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
async def chat(database, tmp_path, monkeypatch, valid_description):
    await database.set_editor(42, "Иркутск")
    result = DraftChat(database, tmp_path, monkeypatch, valid_description)
    yield result
    await result.dispatcher.storage.close()
    await result.bot.session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("notice_failed", [False, True])
async def test_retry_delivers_prepared_draft_without_calling_model_again(chat, database, notice_failed):
    first_photo = None

    async def reject_first_delivery(method):
        nonlocal first_photo
        if isinstance(method, SendPhoto) and first_photo is None:
            first_photo = method
            raise TelegramNetworkError(method, "offline")
        if notice_failed and isinstance(method, SendMessage) and method.text == DELIVERY_RETRY_TEXT:
            raise TelegramNetworkError(method, "still offline")

    chat.before_request.side_effect = reject_first_delivery
    photo = [{"file_id": "file", "file_unique_id": "unique", "width": 1, "height": 1}]
    await chat.send(10, photo=photo)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    assert await database.pending_deliveries(1) == []
    stored = await database.get_draft(draft_id)
    assert stored.status == DraftStatus.PENDING_DELIVERY
    assert stored.pending_preview.text == first_photo.caption
    assert not any(isinstance(method, SendPhoto) for _, method in chat.outgoing)

    await database.close()
    await database.connect()
    await database.initialize()
    # Retrying uses the saved caption and entities even if the template changed.
    chat.services.templates.load.side_effect = RuntimeError("template unavailable")
    if notice_failed:
        await chat.send(11, text="/retry_preview")
    notice_id, notice = chat.outgoing[-1]
    button = notice.reply_markup.inline_keyboard[0][0]
    assert button.callback_data == f"deliver:{draft_id}"
    await asyncio.gather(
        chat.click(notice_id, button.callback_data),
        chat.click(notice_id, button.callback_data),
    )

    preview_id, delivered = chat.outgoing[-1]
    assert isinstance(delivered, SendPhoto)
    assert delivered.caption == first_photo.caption
    assert delivered.caption_entities == first_photo.caption_entities
    assert sum(isinstance(method, SendPhoto) for method in chat.requests) == 2
    chat.agent.generate_event_post.assert_awaited_once()
    chat.agent.regenerate_description.assert_not_awaited()
    stored = await database.get_draft(draft_id)
    assert stored.status == DraftStatus.READY
    assert stored.pending_preview is None
    assert stored.workflow_message_ids[-2:] == [notice_id, preview_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("title_date", ["1 декабря 2026", ""])
async def test_yandex_public_schedule_routes_to_choice_or_manual_date(chat, venue_service, title_date):
    url = "https://afisha.yandex.ru/event/test"
    html = f"""
    <meta property="og:title" content="Концерт {title_date}">
    <script type="application/ld+json">
      {{"@type":"Event","name":"Концерт","startDate":"2020-01-01T00:00:00Z"}}
    </script>
    <script>state=[{{"regularity":{{"singleShowtime":"2026-12-01T21:00:00"}}}},
                   {{"regularity":{{"singleShowtime":"2026-12-01T18:00:00"}}}}]</script>
    """
    chat.services.sources.fetch.return_value = parse_event_page(url, html)
    chat.services.enrichment = EventEnrichmentService(venue_service)
    parsed = chat.services.parser.parse.return_value
    chat.services.parser.parse.return_value = parsed.model_copy(update={"date": None, "event_url": url})
    photo = [{"file_id": "file", "file_unique_id": "unique", "width": 1, "height": 1}]
    await chat.send(10, photo=photo)
    if title_date:
        markup = next(method.reply_markup for method in chat.requests if isinstance(method, EditMessageReplyMarkup))
        assert [row[0].text for row in markup.inline_keyboard] == ["1 декабря · 18:00", "1 декабря · 21:00"]
    else:
        assert chat.outgoing[-1][1].text == "Какая дата мероприятия?"
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.asyncio
async def test_yandex_asks_for_time_after_selecting_venue_without_linked_showtime(chat, venue_service):
    url = "https://afisha.yandex.ru/event/test"
    html = """
    <meta property="og:title" content="Концерт 1 декабря 2026">
    <script type="application/ld+json">[
      {"@type":"Event","name":"Концерт","location":{"name":"Зал А","address":"Улица, 1"}},
      {"@type":"Event","name":"Концерт","location":{"name":"Зал Б","address":"Улица, 2"}}
    ]</script>
    <script>state=[{"singleShowtime":"2026-12-01T18:00:00"},{"singleShowtime":"2026-12-01T21:00:00"}]</script>
    """
    chat.services.sources.fetch.return_value = parse_event_page(url, html)
    chat.services.enrichment = EventEnrichmentService(venue_service)
    parsed = chat.services.parser.parse.return_value
    chat.services.parser.parse.return_value = parsed.model_copy(update={"date": None, "venue": None, "event_url": url})
    photo = [{"file_id": "file", "file_unique_id": "unique", "width": 1, "height": 1}]
    await chat.send(10, photo=photo)
    markup = next(method.reply_markup for method in chat.requests if isinstance(method, EditMessageReplyMarkup))
    assert [row[0].text for row in markup.inline_keyboard] == ["1 декабря · Зал А", "1 декабря · Зал Б"]
    await chat.click(chat.outgoing[-1][0], "source:pick:1")
    prompt_id, prompt = chat.outgoing[-1]
    assert "Зал Б" in prompt.text and "Пришли точное время" in prompt.text
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.send(11, text="21:00", reply_to_message={**chat.message_fields, "message_id": prompt_id})
    assert "Время: 21:00" in chat.outgoing[-1][1].text
    assert "Место: Зал Б" in chat.outgoing[-1][1].text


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

    caption = "Правка первого\n\nБилеты здесь"
    await chat.send(22, text=caption, reply_to_message={
        **chat.message_fields, "message_id": prompt_a,
    })
    preview_id, preview = chat.outgoing[-2]
    notice_id, notice = chat.outgoing[-1]
    assert isinstance(preview, SendPhoto)
    assert preview.caption == caption
    assert isinstance(notice, SendMessage)
    updated_a = await database.get_draft(draft_a.id)
    untouched_b = await database.get_draft(draft_b.id)
    assert updated_a.caption_text == caption
    assert updated_a.workflow_message_ids == [10, 20, prompt_a, 22, preview_id, notice_id]
    assert untouched_b.caption_text is None
    assert untouched_b.workflow_message_ids == [11, 21, prompt_b]
    assert await database.draft_for_edit_prompt(42, prompt_b) == draft_b.id


@pytest.mark.asyncio
@pytest.mark.parametrize("ticket_line", ["Билеты 🎟 здесь", "Билеты можно купить здесь"])
async def test_manual_edit_keeps_ticket_and_footer_links_separate(chat, ticket_line):
    draft = await chat.create_draft([10, 20])
    channel_url = "https://t.me/example_channel"
    template = TemplateData(
        captured_at=datetime.now(timezone.utc),
        footer=RichFragment(text="🙂 Канал здесь", entities=[
            StoredEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id="42"),
            StoredEntity(type="text_link", offset=utf16_length("🙂 Канал "), length=5, url=channel_url),
        ]),
    )
    chat.services.templates.load.return_value = template
    text = PostBuilder().build(draft, template).text.replace("Билеты здесь", ticket_line)
    await chat.click(20, f"edit:{draft.id}")
    await chat.send(22, text=text, reply_to_message={**chat.message_fields, "message_id": chat.outgoing[-1][0]})

    preview = next(method for _, method in chat.outgoing if isinstance(method, SendPhoto))
    assert preview.caption == text
    expected = {
        (draft.event_url, utf16_length(text[:text.index(ticket_line) + ticket_line.index("здесь")]), 5),
        (channel_url, utf16_length(text[:text.index("Канал здесь") + len("Канал ")]), 5),
    }
    links = [entity for entity in preview.caption_entities if entity.type == "text_link"][1:]
    assert {(entity.url, entity.offset, entity.length) for entity in links} == expected
    emoji, = [entity for entity in preview.caption_entities if entity.type == "custom_emoji"]
    assert (emoji.offset, emoji.length, emoji.custom_emoji_id) == (utf16_length(text[:text.index("🙂")]), 2, "42")


@pytest.mark.asyncio
@pytest.mark.parametrize("ticket_lines", ["Билеты здесь\nБилеты здесь", "", "Билеты здесь\nБилеты можно купить здесь"])
async def test_manual_edit_requires_ticket_correction_before_preview(chat, database, ticket_lines):
    draft = await chat.create_draft([10, 20])
    channel_url = "https://t.me/example_channel"
    template = TemplateData(
        captured_at=datetime.now(timezone.utc),
        footer=RichFragment(text="🙂 Канал здесь", entities=[
            StoredEntity(type="text_link", offset=utf16_length("🙂 Канал "), length=5, url=channel_url),
        ]),
    )
    chat.services.templates.load.return_value = template
    original = PostBuilder().build(draft, template).text
    await chat.click(20, f"edit:{draft.id}")
    prompt_id, _ = chat.outgoing[-1]
    await chat.send(22, text=original.replace("Билеты здесь", ticket_lines), reply_to_message={
        **chat.message_fields, "message_id": prompt_id,
    })
    assert not any(isinstance(method, SendPhoto) for method in chat.requests)
    assert (await database.get_draft(draft.id)).caption_text is None
    correction_id, correction = chat.outgoing[-1]
    assert "одну строку с билетами" in correction.text and isinstance(correction.reply_markup, ForceReply)
    assert await database.draft_for_edit_prompt(42, correction_id) == draft.id

    fixed = original.replace("Билеты здесь", "Билеты можно купить здесь")
    await chat.send(23, text=fixed, reply_to_message={**chat.message_fields, "message_id": correction_id})
    _, preview = chat.outgoing[-1]
    assert isinstance(preview, SendPhoto)
    assert preview.caption == fixed
    footer_link = next(entity for entity in preview.caption_entities if entity.url == channel_url)
    assert (footer_link.offset, footer_link.length) == (utf16_length(fixed[:fixed.index("Канал здесь") + len("Канал ")]), 5)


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
    caption = "Концерт в новом зале\nВстречаемся 9 декабря.\n\nБилеты здесь"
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
