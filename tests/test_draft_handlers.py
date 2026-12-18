import asyncio
import json
from datetime import datetime, timezone
from http.client import HTTPResponse
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import (
    AnswerCallbackQuery, DeleteMessages, EditMessageCaption, EditMessageReplyMarkup, EditMessageText, SendMessage, SendPhoto,
)
from aiogram.types import FSInputFile, InlineKeyboardMarkup, Message, Update
from aiohttp import ClientResponseError, RequestInfo
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from app.agent.schemas import AgentResult
from app.agent.client import AgentResponseError
from app.bot.handlers import DELIVERY_RETRY_TEXT, build_router
from app.bot.states import EventStates
from app.models import DraftStatus, ParsedCaption, PendingEvent, RichFragment, StoredEntity, TemplateData, Venue
from app.services.active_operations import ActiveOperations
from app.services.entities import utf16_length
from app.services.generation_queue import GenerationQueue
from app.services.event_enrichment import EventEnrichmentService
from app.services.event_parser import EventParser
from app.services.post_builder import PostBuilder
from app.services.source_events import (
    SourceEvent, SourceEventClient, SourcePageError, SourceSessionUnavailable, _ticketscloud_event, parse_event_page,
)
from test_widget_and_afisha import EVENT_ID, WIDGET_URL, afisha_page, afisha_session_page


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
            database=database, agent=self.agent, queue=GenerationQueue(), builder=PostBuilder(), operations=ActiveOperations(),
            settings=SimpleNamespace(allowed_telegram_user_id=1, caption_limit=1024, root_dir=tmp_path,
                                     default_time="19:00"),
            templates=SimpleNamespace(
                load=AsyncMock(return_value=TemplateData(captured_at=datetime.now(timezone.utc))),
                is_configured=AsyncMock(return_value=True),
            ),
            images=SimpleNamespace(save_photo=AsyncMock(return_value=tmp_path / "poster.jpg"), delete_photo=Mock()),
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

    async def click(self, message_id, data, **message_fields):
        await self.feed(callback_query={
            "id": str(self.update_id), "from": self.user, "chat_instance": "private",
            "message": {**self.message_fields, "message_id": message_id, **message_fields}, "data": data,
        })

    async def send_poster(self, message_id=10, **fields):
        await self.send(
            message_id, photo=[{"file_id": "file", "file_unique_id": "unique", "width": 1, "height": 1}], **fields,
        )

    async def reply(self, message_id, text, *, prompt_id=None, **fields):
        await self.send(
            message_id, text=text, reply_to_message={**self.message_fields, "message_id": prompt_id or self.outgoing[-1][0]},
            **fields,
        )

    def preview_keyboard(self, preview_id):
        for message_id, method in self.outgoing:
            if message_id == preview_id and isinstance(method.reply_markup, InlineKeyboardMarkup):
                return method.reply_markup
        return next(
            method.reply_markup for method in self.requests
            if isinstance(method, EditMessageReplyMarkup) and method.message_id == preview_id and method.reply_markup
        )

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
async def test_first_preview_buttons_can_be_retried_without_resending_photo(chat, database):
    async def lose_buttons_reply(method):
        if isinstance(method, EditMessageReplyMarkup) and method.reply_markup and any(
            row[0].callback_data.startswith("verify:") for row in method.reply_markup.inline_keyboard
        ):
            draft_id = method.reply_markup.inline_keyboard[0][0].callback_data.split(":", 1)[1]
            stored = await database.get_draft(draft_id)
            assert stored.pending_preview.message_id == method.message_id
            assert method.message_id in stored.workflow_message_ids
            chat.before_request.side_effect = None
            raise TelegramNetworkError(method, "Telegram applied the buttons before the connection dropped")

    chat.before_request.side_effect = lose_buttons_reply
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    preview_id, preview = [(mid, method) for mid, method in chat.outgoing if isinstance(method, SendPhoto)][0]
    assert preview.reply_markup is None
    await chat.click(preview_id, f"regen:{draft_id}")
    chat.agent.regenerate_description.assert_not_awaited()
    await chat.click(chat.outgoing[-1][0], f"deliver:{draft_id}")
    assert sum(isinstance(method, SendPhoto) for method in chat.requests) == 1
    assert (await database.get_draft(draft_id)).status == DraftStatus.READY


@pytest.mark.asyncio
async def test_deleted_undelivered_preview_resends_prepared_photo_without_model(chat, database):
    async def fail_attachment(method):
        if isinstance(method, EditMessageReplyMarkup) and method.reply_markup and any(
            row[0].callback_data.startswith("verify:") for row in method.reply_markup.inline_keyboard
        ):
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = fail_attachment
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    old = (await database.get_draft(draft_id)).pending_preview
    _, retry_notice = chat.outgoing[-1]

    async def refuse_deleted_photo(method):
        if isinstance(method, EditMessageReplyMarkup) and method.message_id == old.message_id:
            raise TelegramBadRequest(method, "message to edit not found")

    chat.before_request.side_effect = refuse_deleted_photo
    await chat.click(chat.outgoing[-1][0], retry_notice.reply_markup.inline_keyboard[0][0].callback_data)
    photos = [(message_id, method) for message_id, method in chat.outgoing if isinstance(method, SendPhoto)]
    assert len(photos) == 2 and photos[0][0] == old.message_id
    assert photos[0][1].caption == photos[1][1].caption
    assert photos[0][1].caption_entities == photos[1][1].caption_entities
    stored = await database.get_draft(draft_id)
    assert stored.status == DraftStatus.READY and stored.pending_preview is None
    assert photos[1][0] in stored.workflow_message_ids
    chat.agent.generate_event_post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("local_poster", [True, False])
async def test_refused_generated_preview_photo_uses_local_file_or_preserves_caption_for_replacement(chat, database, local_poster):
    if local_poster:
        chat.services.images.save_photo.return_value.write_bytes(b"synthetic image")

    async def reject_file_id(method):
        if isinstance(method, SendPhoto) and method.photo == "file":
            raise TelegramBadRequest(method, "wrong file identifier/HTTP URL specified")

    chat.before_request.side_effect = reject_file_id
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    sent = chat.outgoing[-1][1]
    if local_poster:
        assert isinstance(sent, SendPhoto) and isinstance(sent.photo, FSInputFile)
        assert await database.pending_deliveries(42) == []
    else:
        (draft_id, _), = await database.pending_deliveries(42)
        draft = await database.get_draft(draft_id)
        assert draft.pending_preview.needs_photo and not draft.pending_preview.manual
        caption = draft.pending_preview.text
        await database.close()
        await database.connect()
        await database.initialize()
        await chat.send(11, text="/retry_preview")
        card_id, card = chat.outgoing[-1]
        assert card.reply_markup.inline_keyboard[0][0].callback_data == f"poster:{draft_id}"
        await chat.click(card_id, f"poster:{draft_id}")
        prompt_id = chat.outgoing[-1][0]
        await chat.send(12, photo=[{"file_id": "new", "file_unique_id": "unique", "width": 1, "height": 1}],
                        reply_to_message={**chat.message_fields, "message_id": prompt_id})
        sent = chat.outgoing[-1][1]
        assert isinstance(sent, SendPhoto) and (sent.photo, sent.caption) == ("new", caption)
        assert (await database.get_draft(draft_id)).status == DraftStatus.READY
    chat.agent.generate_event_post.assert_awaited_once()


@pytest.mark.asyncio
async def test_stale_afisha_alternative_requires_a_matching_direct_url(chat, venue_service):
    base = "https://afisha.ru/concert/test/"
    stale, wrong, correct = (base + f"?priorityDates={value}" for value in ("stale", "wrong", "correct!"))
    source = SourceEvent(
        provider="afisha", source_url=base, date="21 ноября", time="21:00",
        venue_name="Клуб", session_key=("/concert/test", "correct!"),
    )
    chat.services.enrichment = EventEnrichmentService(venue_service)
    parsed = chat.services.parser.parse.return_value
    chat.services.parser.parse.return_value = parsed.model_copy(update={"event_url": stale})
    chat.services.sources.fetch.side_effect = [
        SourceSessionUnavailable([source]), SourcePageError("offline"),
        [source.model_copy(update={"session_key": ("/concert/test", "wrong")})], [source],
    ]
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:pick:0")
    await chat.reply(11, correct)
    assert "Не удалось проверить" in chat.outgoing[-1][1].text
    await chat.reply(12, wrong)
    assert "Ссылка не подтверждает" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.reply(13, correct)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert "Время: 21:00" in preview.caption
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [correct, correct]


@pytest.mark.asyncio
@pytest.mark.parametrize("recover_card", [False, True])
async def test_afisha_reselection_survives_an_undelivered_chooser(chat, venue_service, recover_card):
    base = "https://afisha.ru/concert/test/"
    url = base + "?priorityDates=choice!"
    original = SourceEvent(
        provider="afisha", source_url=base, date="21 ноября", time="19:00", venue_name="Клуб",
        session_key=("/concert/test", "choice!"),
    )
    updated = original.model_copy(update={"time": "21:00"})
    chat.services.enrichment = EventEnrichmentService(venue_service)
    chat.services.sources.fetch.side_effect = [SourceSessionUnavailable([original]), [updated], [updated], [updated]]
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:pick:0")
    link_prompt_id = chat.outgoing[-1][0]

    async def fail_chooser(method):
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, InlineKeyboardMarkup):
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = fail_chooser
    await chat.reply(11, url, prompt_id=link_prompt_id)
    failed_card_id, failure_notice = chat.outgoing[-1]
    assert "/retry_request" in failure_notice.text
    state = chat.dispatcher.fsm.get_context(chat.bot, chat_id=42, user_id=42, destiny="poster:10")
    assert await state.get_state() == EventStates.waiting_url.state
    staged = await state.get_data()
    assert staged["prompt_message_id"] == link_prompt_id
    assert staged["expected_source"]["time"] == "19:00"
    assert staged["source_candidates"][0]["time"] == "19:00"
    chat.before_request.side_effect = None
    if recover_card:
        await chat.reply(12, "/retry_request", prompt_id=failed_card_id)
    else:
        await chat.reply(12, url, prompt_id=link_prompt_id)
    choice_id, card = chat.outgoing[-1]
    assert "сеанса изменились" in card.text
    assert (await state.get_data())["source_candidates"][0]["time"] == "21:00"
    await chat.click(choice_id, "source:pick:0")
    await chat.reply(13, url)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert "Время: 21:00" in preview.caption
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [url, url]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_changed", [False, True])
async def test_unavailable_afisha_replacement_reopens_choice_and_accepts_hidden_url(chat, venue_service, session_changed):
    base = "https://afisha.ru/concert/test/"
    first = SourceEvent(
        provider="afisha", source_url=base, date="21 ноября", time="18:00",
        venue_name="Клуб", session_key=("/concert/test", "first"),
    )
    selector = "first" if session_changed else "second!"
    second = first.model_copy(update={"session_key": ("/concert/test", selector), "time": "21:00"})
    chat.services.enrichment = EventEnrichmentService(venue_service)
    chat.services.sources.fetch.side_effect = [
        SourceSessionUnavailable([first]), [second] if session_changed else SourceSessionUnavailable([second]), [second],
    ]
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:pick:0")
    await chat.reply(11, base + "?priorityDates=first")
    card_id, card = chat.outgoing[-1]
    assert ("сеанса изменились" if session_changed else "Сеанс из ссылки больше не найден") in card.text
    actions = [row[0].callback_data for row in chat.preview_keyboard(card_id).inline_keyboard]
    assert actions == ["source:pick:0", "source:change_url", "source:back", "source:cancel"]
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.click(card_id, "source:pick:0")
    url = base + f"?priorityDates={selector}"
    await chat.reply(12, "🎟 Билеты", entities=[
        {"type": "text_link", "offset": utf16_length("🎟 "), "length": utf16_length("Билеты"), "url": url},
    ])
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert "Время: 21:00" in preview.caption
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [url, url]


@pytest.mark.asyncio
async def test_city_mismatch_requires_a_corrected_source_before_generation(chat, venue_service):
    url = "https://qtickets.ru/event/test"
    source, = parse_event_page(url, """
        <script type="application/ld+json">
          {"@type":"MusicEvent","name":"Артист","location":{"name":"Клуб","address":
           {"streetAddress":"Улица, 1","addressLocality":"Москва"}}}
        </script>""")
    def string_address(address):
        return parse_event_page(url, f"""
            <script type="application/ld+json">
              {{"@type":"MusicEvent","name":"Артист","location":{{"name":"Клуб","address":"{address}"}},
                "description":"Описание события"}}
            </script>""")

    chat.services.sources.fetch.side_effect = [
        [source], SourcePageError("offline"), string_address("Москва, Улица, 1"), string_address("Улица, 1"),
        [source.model_copy(update={"venue_city": "г. Иркутск", "description": "Описание события"})],
    ]
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    card_id, card = chat.outgoing[-1]
    assert "Москва" in card.text and "Иркутск" in card.text
    await chat.click(card_id, "source:change_url")
    await chat.reply(11, url)
    assert "Не удалось проверить" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.reply(12, "https://qtickets.ru/event/another")
    assert "Москва" in chat.outgoing[-1][1].text
    await chat.click(chat.outgoing[-1][0], "source:change_url")
    await chat.reply(13, "https://qtickets.ru/event/unknown-city")
    assert "не удалось подтвердить город «Иркутск»" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.click(chat.outgoing[-1][0], "source:change_url")
    await chat.reply(14, "https://qtickets.ru/event/correct-city")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    assert chat.outgoing[-1][1].caption.startswith("АРТИСТ В ИРКУТСКЕ!")


@pytest.mark.asyncio
async def test_qtickets_utc_fact_survives_fetch_with_sparse_json_ld(chat, venue_service, monkeypatch):
    url = "https://qtickets.ru/event/test"
    client = SourceEventClient()
    html = """
    <meta property="og:title" content="Билеты на концерт Артист, 21 ноября 2026, Клуб">
    <meta property="og:description" content="Описание программы.">
    <script type="application/ld+json">{"@type":"Event","startDate":"2026-11-21T13:00:00Z"}</script>
    """
    monkeypatch.setattr(client, "_fetch_html", lambda requested_url: (html, requested_url))
    event, = await client.fetch(url)
    assert event.time_needs_confirmation and event.time is None
    assert (event.artist, event.venue_name, event.description) == ("Артист", "Клуб", "Описание программы.")
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources = client
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.asyncio
async def test_qtickets_never_combines_date_and_time_from_different_sessions_in_preview(chat, venue_service):
    url = "https://qtickets.ru/event/test"
    html = """
    <meta property="og:title" content="Артист 13 декабря 2026, Клуб в 21:00">
    <script type="application/ld+json">{"@type":"Event","startDate":"2026-12-12"}</script>
    """
    chat.services.parser.parse.return_value.date = None
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = parse_event_page(url, html)
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.reply(11, "18:15")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    assert "Дата: 12 декабря" in chat.outgoing[-1][1].caption
    assert "Время: 18:15" in chat.outgoing[-1][1].caption


@pytest.mark.asyncio
@pytest.mark.parametrize("include_second_ticket", [False, True])
async def test_profile_cannot_displace_ticket_link_or_resolve_competing_tickets(chat, venue_service, include_second_ticket):
    url = "https://qtickets.ru/event/test?ref=exact!"
    caption_start = "🎸 Артист\n"
    profile = "Профиль"
    caption = f"{caption_start}{profile}\n21 ноября\nКлуб\n{url}"
    if include_second_ticket:
        caption += "\nhttps://www.afisha.ru/concert/other/"
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    chat.services.parser = EventParser(venue_service)
    await chat.send_poster(caption=caption, caption_entities=[
        {"type": "text_link", "offset": utf16_length(caption_start), "length": utf16_length(profile),
         "url": "https://example.com/profile"},
    ])
    if include_second_ticket:
        chat.services.sources.fetch.assert_not_awaited()
        chat.agent.generate_event_post.assert_not_awaited()
        assert "Пришли одну ссылку на билеты" in chat.outgoing[-1][1].text
        await chat.reply(11, url)
    chat.services.sources.fetch.assert_awaited_once_with(url)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert profile not in preview.caption
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [url, url]


@pytest.mark.asyncio
async def test_linked_artist_text_remains_editor_fact_in_the_preview(chat, venue_service):
    url = "https://qtickets.ru/event/test"
    artist = "Группа редактора 🎸"
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    chat.services.parser = EventParser(venue_service)
    chat.services.sources.fetch.return_value = [
        SourceEvent(provider="qtickets", source_url=url, artist="Группа из источника",
                    description="Описание события."),
    ]
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster(caption=f"{artist}\n21 ноября\nКлуб\n{url}", caption_entities=[
        {"type": "text_link", "offset": 0, "length": utf16_length(artist), "url": "https://example.com/profile"},
    ])
    assert artist in chat.outgoing[-1][1].text and "Группа из источника" in chat.outgoing[-1][1].text
    await chat.click(chat.outgoing[-1][0], "source:confirm_artist")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert preview.caption.startswith("ГРУППА РЕДАКТОРА 🎸 В ИРКУТСКЕ!")
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [url, url]


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_url", [False, True])
async def test_artist_conflict_requires_an_explicit_decision_before_showtime_or_preview(chat, venue_service, replace_url):
    initial = "https://qtickets.ru/event/group-b"
    corrected = "https://qtickets.ru/event/group-a"
    chat.services.parser.parse.return_value.artist = "Группа А"
    chat.services.parser.parse.return_value.event_url = initial
    other_artist = SourceEvent(
        provider="qtickets", source_url=initial, artist="Группа Б", date="21 ноября", time="21:00",
        venue_name="Клуб",
    )
    own_artist = other_artist.model_copy(update={"source_url": corrected, "artist": "Группа А", "time": "20:00"})
    chat.services.sources.fetch.side_effect = [[other_artist], [own_artist]]
    chat.services.enrichment = EventEnrichmentService(venue_service)

    await chat.send_poster()
    card_id, warning = chat.outgoing[-1]
    assert "Группа А" in warning.text and "Группа Б" in warning.text
    assert "21:00" not in warning.text
    await chat.click(card_id, "source:confirm")
    chat.agent.generate_event_post.assert_not_awaited()
    if replace_url:
        await chat.click(card_id, "source:change_url")
        await chat.reply(11, corrected)
    else:
        await chat.click(card_id, "source:confirm_artist")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert preview.caption.startswith("ГРУППА А В ИРКУТСКЕ!")
    assert f"Время: {'20:00' if replace_url else '21:00'}" in preview.caption
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [
        corrected if replace_url else initial,
    ] * 2


@pytest.mark.asyncio
async def test_artist_edit_checks_source_again_and_replacement_discards_previous_source_time(chat, venue_service):
    initial = "https://qtickets.ru/event/group-b"
    corrected = "https://qtickets.ru/event/group-a"
    chat.services.parser.parse.return_value.artist = None
    chat.services.parser.parse.return_value.event_url = initial
    chat.services.sources.fetch.side_effect = [
        [SourceEvent(provider="qtickets", source_url=initial, artist="Группа Б", time="21:00")],
        [SourceEvent(provider="qtickets", source_url=corrected, artist="Группа А")],
    ]
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:edit:artist")
    await chat.reply(11, "Группа А")
    assert "Группа Б" in chat.outgoing[-1][1].text
    await chat.click(chat.outgoing[-1][0], "source:change_url")
    await chat.reply(12, corrected)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    assert isinstance(chat.outgoing[-1][1], SendPhoto)
    assert "Время: 19:00" in chat.outgoing[-1][1].caption


@pytest.mark.asyncio
async def test_structured_locality_cannot_hide_a_conflicting_city_in_street_address(chat, venue_service):
    url = "https://qtickets.ru/event/test"
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = parse_event_page(url, """
        <script type="application/ld+json">
          {"@type":"Event","name":"Артист","location":{"name":"Клуб","address":{
            "addressLocality":"Иркутск","streetAddress":"г. Москва, ул. Арбат, 12"}}}
        </script>""")
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    card_id, card = chat.outgoing[-1]
    assert "разные города" in card.text and "Иркутск" in card.text and "Москва" in card.text
    assert [row[0].callback_data for row in chat.preview_keyboard(card_id).inline_keyboard] == [
        "source:change_url", "source:back", "source:cancel",
    ]
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_venue_in_caption", [False, True])
async def test_duplicate_named_venues_use_source_address_and_request_it_after_manual_edit(
    chat, venue_service, include_venue_in_caption,
):
    url = "https://qtickets.ru/event/test"
    directory = venue_service.for_city("Иркутск")
    await directory.add_custom_venue("Клуб", "ул. Первая, 1")
    second = await directory.add_custom_venue("Клуб", "ул. Вторая, 2")
    chat.services.venues = venue_service
    chat.services.parser = EventParser(venue_service)
    chat.services.enrichment = EventEnrichmentService(venue_service)
    chat.services.sources.fetch.return_value = [
        SourceEvent(provider="qtickets", source_url=url, artist="Артист", date="12 декабря",
                    time="20:30", venue_name="Клуб", venue_address=second.address),
    ]
    caption = f"Артист\n12 декабря\nКлуб\n{url}" if include_venue_in_caption else url
    await chat.send_poster(caption=caption)
    card_id, card = chat.outgoing[-1]
    assert f"Адрес: {second.address}" in card.text and "Время: 20:30" in card.text
    await chat.click(card_id, "source:edit:venue")
    await chat.reply(11, "Клуб")
    assert "Пришли её адрес" in chat.outgoing[-1][1].text
    await chat.reply(12, "г. Иркутск, улица Вторая, 2")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert "Адрес площадки: г. Иркутск, улица Вторая, 2" in preview.caption
    assert "Время: 20:30" in preview.caption
    assert len(await directory.list_venues()) == 2


@pytest.mark.asyncio
async def test_qtickets_ask_for_time_when_metadata_describes_another_artist(chat, venue_service):
    url = "https://qtickets.ru/event/test"
    chat.services.parser.parse.return_value.artist = None
    chat.services.parser.parse.return_value.date = None
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = parse_event_page(url, """
        <meta property="og:title" content="Группа Б 12 декабря 2026, Клуб в 21:00">
        <script type="application/ld+json">
          {"@type":"Event","name":"Группа А","startDate":"2026-12-12","location":{"name":"Клуб"}}
        </script>""")
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.reply(11, "19:30")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    assert chat.outgoing[-1][1].caption.startswith("ГРУППА А В ИРКУТСКЕ!")
    assert "Время: 19:30" in chat.outgoing[-1][1].caption


@pytest.mark.asyncio
async def test_ambiguous_city_suffix_requires_a_corrected_local_address(chat, venue_service):
    url = "https://qtickets.ru/event/test"
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = parse_event_page(url, """
        <script type="application/ld+json">
          {"@type":"Event","name":"Артист","location":{"name":"Клуб","address":"Арбат, 12, Москва"}}
        </script>""")
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    assert "Уточни город площадки" in chat.outgoing[-1][1].text
    assert "Арбат, 12, Москва" in chat.outgoing[-1][1].text
    for mid, invalid in (
        (11, "г. Москва, ул. Арбат, 12"),
        (12, "г. Иркутск, Россия"),
        (13, "г. Иркутск, г. Москва"),
        (14, "г. Иркутск, г. Москва, ул. Арбат, 12"),
        (15, "Иркутск, г. Иркутск"),
    ):
        await chat.reply(mid, invalid)
        assert "Уточни город площадки" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()
    address = "г. Иркутск, ул. Ленина, 7"
    await chat.reply(16, address)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    await chat.click(chat.outgoing[-1][0], "venue:once")
    assert f"Адрес площадки: {address}" in chat.outgoing[-1][1].caption
    assert "Москва" not in chat.outgoing[-1][1].caption


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", ["ДК Энергетик", "Энергетик"])
async def test_venue_name_at_start_of_string_address_is_not_a_city(chat, venue_service, venue):
    url = "https://qtickets.ru/event/test"
    address = f"{venue}, ул. Ленина, 1"
    chat.services.parser.parse.return_value.venue = None
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = parse_event_page(url, f"""
        <script type="application/ld+json">
          {{"@type":"Event","name":"Артист","location":{{"name":"{venue}","address":"{address}"}}}}
        </script>""")
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    assert "Проверь перед генерацией" in chat.outgoing[-1][1].text
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    await chat.click(chat.outgoing[-1][0], "venue:once")
    assert f"Адрес площадки: {address}" in chat.outgoing[-1][1].caption


@pytest.mark.asyncio
@pytest.mark.parametrize("address", [
    {"@type": "PostalAddress", "addressLocality": "Иркутск", "addressCountry": "Россия"},
    "г. Иркутск, Россия",
    "г. Иркутск, этаж 2",
])
async def test_city_and_country_do_not_fill_unknown_venue_address(chat, venue_service, address):
    url = "https://qtickets.ru/event/test"
    chat.services.venues = venue_service
    chat.services.parser.parse.return_value.venue = None
    chat.services.parser.parse.return_value.event_url = url
    item = {"@type": "Event", "name": "Артист", "location": {"name": "Зал А", "address": address}}
    chat.services.sources.fetch.return_value = parse_event_page(
        url, f'<script type="application/ld+json">{json.dumps(item)}</script>',
    )
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    assert "Пришли её адрес" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()
    city = venue_service.for_city("Иркутск")
    assert await city.list_venues() == []
    await chat.reply(11, "г. Иркутск, Россия")
    assert "Пришли полный адрес" in chat.outgoing[-1][1].text
    await chat.reply(12, "ул. Ленина, 7")
    await chat.click(chat.outgoing[-1][0], "venue:save")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    assert "Адрес площадки: ул. Ленина, 7" in chat.outgoing[-1][1].caption
    venue, = await city.list_venues()
    assert venue.address == "ул. Ленина, 7"


@pytest.mark.asyncio
@pytest.mark.parametrize(("framing", "truncated"), [
    ("chunked", True), ("chunked", False), ("content-length", True), ("content-length", False), ("close", False),
])
async def test_source_page_uses_only_complete_http_body(chat, monkeypatch, venue_service, framing, truncated):
    url = "https://qtickets.ru/event/test"
    chat.services.parser.parse.return_value.event_url = url
    chat.services.parser.parse.return_value.date = None
    chat.services.sources = SourceEventClient()
    chat.services.enrichment = EventEnrichmentService(venue_service)

    html = '<meta property="og:title" content="Артист 23 ноября, Клуб">'.encode()
    headers = b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
    declared_length = len(html) + (3 if truncated else 0)
    if framing == "chunked":
        headers += b"Transfer-Encoding: chunked\r\n"
        body = f"{declared_length:x}\r\n".encode() + html
        if not truncated:
            body += b"\r\n0\r\n\r\n"
    else:
        if framing == "content-length":
            headers += f"Content-Length: {declared_length}\r\n".encode()
        body = html

    def open_page(request, *, timeout):
        connection = SimpleNamespace(makefile=lambda mode: BytesIO(headers + b"\r\n" + body))
        response = HTTPResponse(connection)
        response.begin()
        response.url = request.full_url
        return response

    monkeypatch.setattr(
        "app.services.source_events.urllib.request.build_opener",
        lambda *_: SimpleNamespace(open=open_page),
    )

    await chat.send_poster()
    date_prompt_id, date_prompt = chat.outgoing[-1]
    chat.agent.generate_event_post.assert_not_awaited()
    if truncated:
        assert date_prompt.text == "Какая дата мероприятия?"
        await chat.reply(11, "22 ноября", prompt_id=date_prompt_id)
        await chat.click(chat.outgoing[-1][0], "source:confirm")
        expected_date = "22 ноября"
    else:
        assert "Дата: 23 ноября" in date_prompt.text
        await chat.click(date_prompt_id, "source:confirm")
        expected_date = "23 ноября"
    _, preview = chat.outgoing[-1]
    assert isinstance(preview, SendPhoto)
    assert f"Дата: {expected_date}" in preview.caption
    assert any(entity.url == url for entity in preview.caption_entities)
    chat.agent.generate_event_post.assert_awaited_once()


@pytest.mark.asyncio
async def test_link_prompt_survives_failed_confirmation_card_after_lookup(chat):
    url = "https://qtickets.ru/event/test"
    chat.services.parser.parse.return_value.event_url = None
    await chat.send_poster()
    link_prompt_id = chat.outgoing[-1][0]

    async def fail_confirmation_once(method):
        if isinstance(method, SendMessage) and method.text.startswith("Нашёл данные"):
            chat.before_request.side_effect = None
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = fail_confirmation_once
    await chat.reply(11, url, prompt_id=link_prompt_id)
    lookup_id = next(mid for mid, method in chat.outgoing if method.text.startswith("🔎 Читаю страницу"))
    assert await chat.database.request_for_prompt(42, lookup_id) is None
    assert "/retry_request" in chat.outgoing[-1][1].text
    await chat.reply(12, url, prompt_id=link_prompt_id)
    assert "Проверь перед генерацией" in chat.outgoing[-1][1].text
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview_id, preview = chat.outgoing[-1]
    draft_id = chat.preview_keyboard(preview_id).inline_keyboard[0][0].callback_data.split(":", 1)[1]
    assert lookup_id in (await chat.database.get_draft(draft_id)).workflow_message_ids
    assert isinstance(preview, SendPhoto) and chat.services.sources.fetch.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
async def test_undelivered_chooser_preserves_observed_status_check_in_link_retry(chat, blocked):
    url = "https://qtickets.ru/event/test"
    chat.services.parser.parse.return_value.event_url = None
    active = SourceEvent(provider="qtickets", source_url=url, date="22 ноября", time="19:00",
                         venue_name="Клуб", event_status="eventscheduled")
    selected = active.model_copy(update={"date": "21 ноября", "event_status": "eventcancelled" if blocked else "eventscheduled"})
    chat.services.sources.fetch.side_effect = [[active, selected], SourcePageError("offline")]
    await chat.send_poster()
    link_prompt_id = chat.outgoing[-1][0]

    async def fail_chooser(method):
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, InlineKeyboardMarkup):
            raise TelegramNetworkError(method, "chooser not delivered")

    chat.before_request.side_effect = fail_chooser
    await chat.reply(11, url, prompt_id=link_prompt_id)
    assert "/retry_request" in chat.outgoing[-1][1].text
    chat.before_request.side_effect = None
    await chat.reply(12, url, prompt_id=link_prompt_id)
    result = chat.outgoing[-1][1]
    if blocked:
        assert isinstance(result, SendMessage) and "Не удалось проверить событие" in result.text
        chat.agent.generate_event_post.assert_not_awaited()
    else:
        await chat.click(chat.outgoing[-1][0], "source:confirm")
        preview = chat.outgoing[-1][1]
        assert isinstance(preview, SendPhoto) and "Дата: 21 ноября" in preview.caption


@pytest.mark.asyncio
@pytest.mark.parametrize("unverified", ["other_city", "other_artist", "local_city"])
async def test_undelivered_source_clarification_preserves_negative_evidence_during_lookup_outage(chat, unverified):
    url = "https://qtickets.ru/event/test"
    chat.services.parser.parse.return_value.event_url = None
    verified = SourceEvent(provider="qtickets", source_url=url, artist="Артист", venue_name="Клуб", venue_city="Иркутск")
    initial = {
        "other_city": {"venue_city": None, "venue_city_candidate": "Ангарск"},
        "other_artist": {"artist": "Другой артист"},
        "local_city": {"venue_city": None, "venue_city_candidate": "Иркутск"},
    }[unverified]
    chat.services.sources.fetch.side_effect = [[verified.model_copy(update=initial)], SourcePageError("offline"), [verified]]
    await chat.send_poster()
    link_prompt_id = chat.outgoing[-1][0]

    async def fail_clarification(method):
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, InlineKeyboardMarkup):
            raise TelegramNetworkError(method, "clarification not delivered")

    chat.before_request.side_effect = fail_clarification
    await chat.reply(11, url, prompt_id=link_prompt_id)
    assert "/retry_request" in chat.outgoing[-1][1].text
    chat.before_request.side_effect = None
    await chat.reply(12, url, prompt_id=link_prompt_id)
    result = chat.outgoing[-1][1]
    if unverified == "local_city":
        await chat.click(chat.outgoing[-1][0], "source:confirm")
        assert isinstance(chat.outgoing[-1][1], SendPhoto)
        return

    assert isinstance(result, SendMessage) and "Не удалось проверить событие" in result.text
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.reply(13, url)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto)
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [url, url]


@pytest.mark.asyncio
@pytest.mark.parametrize("alternatives_available", [False, True])
async def test_failed_stale_afisha_chooser_does_not_make_unverified_ticket_link_usable(chat, alternatives_available):
    base = "https://afisha.ru/concert/test/"
    stale, valid_url = (base + f"?priorityDates={key}" for key in ("stale", "verified!"))
    alternative = SourceEvent(provider="afisha", source_url=base, date="21 ноября", time="19:00",
                              venue_name="Клуб", session_key=("/concert/test", "verified!"))
    chat.services.parser.parse.return_value.event_url = None
    chat.services.sources.fetch.side_effect = [
        SourceSessionUnavailable([alternative] if alternatives_available else []), SourcePageError("offline"), [alternative],
    ]
    await chat.send_poster()
    link_prompt_id = chat.outgoing[-1][0]

    async def fail_chooser(method):
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, InlineKeyboardMarkup):
            raise TelegramNetworkError(method, "chooser not delivered")

    chat.before_request.side_effect = fail_chooser
    await chat.reply(11, stale, prompt_id=link_prompt_id)
    assert "/retry_request" in chat.outgoing[-1][1].text
    chat.before_request.side_effect = None
    await chat.reply(12, stale, prompt_id=link_prompt_id)
    result = chat.outgoing[-1][1]
    assert isinstance(result, SendMessage) and "Не удалось проверить событие" in result.text
    chat.agent.generate_event_post.assert_not_awaited()

    await chat.reply(13, valid_url)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [valid_url, valid_url]


@pytest.mark.asyncio
@pytest.mark.parametrize(("address", "conflicting"), [
    ("ул. Арбат, 12, Москва", True),
    ("Ленинский район, ул. Ленина, 1", False),
])
async def test_first_source_checks_trailing_city_and_accepts_district_address(chat, venue_service, address, conflicting):
    url = "https://qtickets.ru/event/test"
    chat.services.sources.fetch.return_value = parse_event_page(url, f"""
        <script type="application/ld+json">
          {{"@type":"MusicEvent","name":"Артист","location":{{"name":"Клуб","address":"{address}"}}}}
        </script>""")
    chat.services.parser.parse.return_value.venue = None
    chat.services.parser.parse.return_value.event_url = url
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    card_id, card = chat.outgoing[-1]
    if conflicting:
        assert "Москва" in card.text and "Иркутск" in card.text
        chat.agent.generate_event_post.assert_not_awaited()
    else:
        assert "Проверь перед генерацией" in card.text
        await chat.click(card_id, "source:confirm")
        await chat.click(chat.outgoing[-1][0], "venue:once")
        assert f"Адрес площадки: {address}" in chat.outgoing[-1][1].caption


@pytest.mark.asyncio
async def test_confirmation_stays_actionable_when_generation_status_fails(chat):
    async def reject_first_status(method):
        if isinstance(method, SendMessage) and method.text == "⚙️ Делаю пост…":
            chat.before_request.side_effect = None
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = reject_first_status
    await chat.send_poster()
    card_id = chat.outgoing[-1][0]
    await chat.click(card_id, "source:confirm")
    chat.agent.generate_event_post.assert_not_awaited()
    assert not any(isinstance(method, EditMessageReplyMarkup) and method.message_id == card_id
                   and method.reply_markup is None for method in chat.requests)
    await chat.click(card_id, "source:confirm")
    assert isinstance(chat.outgoing[-1][1], SendPhoto)
    await chat.click(card_id, "source:confirm")
    chat.agent.generate_event_post.assert_awaited_once()


@pytest.mark.asyncio
async def test_saving_venue_twice_after_telegram_failure_keeps_one_row(chat, venue_service):
    chat.services.venues = venue_service
    chat.services.parser.parse.return_value.venue = None
    chat.services.parser.parse.return_value.unknown_venue_name = "Зал А"
    chat.services.sources.fetch.side_effect = SourcePageError("offline")
    await chat.send_poster()
    await chat.reply(11, "Улица А, 1")
    save_card_id = chat.outgoing[-1][0]

    async def reject_ack_and_status(method):
        if isinstance(method, AnswerCallbackQuery) and method.text == "Площадка сохранена":
            raise TelegramNetworkError(method, "callback response lost")
        if isinstance(method, SendMessage) and method.text == "⚙️ Делаю пост…":
            chat.before_request.side_effect = None
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = reject_ack_and_status
    await chat.click(save_card_id, "venue:save")
    confirm_card_id = chat.outgoing[-1][0]
    await chat.click(confirm_card_id, "source:confirm")
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.click(save_card_id, "venue:save")
    await chat.click(confirm_card_id, "source:confirm")
    assert [(venue.name, venue.address) for venue in await venue_service.for_city("Иркутск").list_venues()] == [
        ("Зал А", "Улица А, 1"),
    ]
    chat.agent.generate_event_post.assert_awaited_once()


@pytest.mark.asyncio
async def test_open_posters_reuse_the_same_saved_venue(chat, venue_service):
    chat.services.venues = venue_service
    chat.services.parser.parse.return_value.venue = None
    chat.services.parser.parse.return_value.unknown_venue_name = "Зал А"
    chat.services.sources.fetch.side_effect = SourcePageError("offline")
    await chat.send_poster(10)
    first_prompt = chat.outgoing[-1][0]
    await chat.send_poster(11)
    second_prompt = chat.outgoing[-1][0]
    await chat.reply(12, "Улица А, 1", prompt_id=first_prompt)
    first_save = chat.outgoing[-1][0]
    await chat.reply(13, "Улица А, 1", prompt_id=second_prompt)
    second_save = chat.outgoing[-1][0]
    await asyncio.gather(chat.click(first_save, "venue:save"), chat.click(second_save, "venue:save"))
    await asyncio.gather(*(chat.click(mid, "source:confirm") for mid, _ in chat.outgoing[-2:]))
    saved, = await venue_service.for_city("Иркутск").list_venues()
    assert (saved.name, saved.address) == ("Зал А", "Улица А, 1")
    assert chat.agent.generate_event_post.await_count == 2


@pytest.mark.asyncio
async def test_address_answer_to_superseded_prompt_cannot_set_new_venue_address(chat, venue_service):
    chat.services.venues = venue_service
    chat.services.parser.parse.return_value.venue = None
    chat.services.parser.parse.return_value.unknown_venue_name = "Зал А"
    chat.services.enrichment = EventEnrichmentService(venue_service)
    chat.services.sources.fetch.return_value = [SourceEvent(
        provider="qtickets", source_url="https://qtickets.ru/event/test", description="Программа концерта",
    )]
    await chat.send_poster()
    old_prompt_id = chat.outgoing[-1][0]
    await chat.reply(11, "Улица А, 1")
    await chat.click(chat.outgoing[-1][0], "venue:once")
    await chat.click(chat.outgoing[-1][0], "source:edit:venue")
    await chat.reply(12, "Зал Б")
    new_prompt_id = chat.outgoing[-1][0]
    await chat.reply(13, "Улица А, 1", prompt_id=old_prompt_id)
    assert "запрос уже устарел" in chat.outgoing[-1][1].text
    await chat.reply(14, "Улица Б, 2", prompt_id=new_prompt_id)
    await chat.click(chat.outgoing[-1][0], "venue:once")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert "Место: Зал Б" in preview.caption
    assert "Адрес площадки: Улица Б, 2" in preview.caption


@pytest.mark.asyncio
async def test_source_card_buttons_are_sent_inline_and_routed_before_generation(chat):
    async def reject_markup_attachment(method):
        if isinstance(method, EditMessageReplyMarkup) and method.reply_markup:
            raise TelegramBadRequest(method, "message can't be edited")

    chat.before_request.side_effect = reject_markup_attachment
    await chat.send_poster()
    card_id, card = chat.outgoing[-1]
    assert card.reply_markup.inline_keyboard[0][0].callback_data == "source:confirm"
    assert not any(isinstance(method, EditMessageReplyMarkup) for method in chat.requests)
    assert await chat.database.request_for_prompt(42, card_id) == 10
    chat.before_request.side_effect = None
    await chat.click(card_id, "source:confirm")
    assert isinstance(chat.outgoing[-1][1], SendPhoto)


@pytest.mark.asyncio
@pytest.mark.parametrize("notice_fails", [False, True])
async def test_failed_confirmation_send_keeps_original_session_choice_active(chat, venue_service, notice_fails):
    source = SourceEvent(
        provider="yandex_afisha", source_url="https://afisha.yandex.ru/event/test",
        date="21 ноября", time="18:00", venue_name="Клуб",
    )
    chat.services.enrichment = EventEnrichmentService(venue_service)
    chat.services.sources.fetch.return_value = [source, source.model_copy(update={"time": "21:00"})]
    await chat.send_poster()
    choice_id = chat.outgoing[-1][0]

    async def fail_confirmation_once(method):
        if isinstance(method, SendMessage) and (
            method.text.startswith("Нашёл данные") or (notice_fails and "/retry_request" in method.text)
        ):
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = fail_confirmation_once
    await chat.click(choice_id, "source:pick:0")
    assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    assert not any(isinstance(method, EditMessageReplyMarkup) and method.message_id == choice_id
                   and method.reply_markup is None for method in chat.requests)
    chat.before_request.side_effect = None
    await chat.click(choice_id, "source:pick:1")
    assert "Время: 21:00" in chat.outgoing[-1][1].text
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    assert "Время: 21:00" in chat.outgoing[-1][1].caption


@pytest.mark.asyncio
async def test_reply_retry_restores_card_after_failed_initial_inline_send(chat):
    async def fail_inline_send(method):
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, InlineKeyboardMarkup):
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = fail_inline_send
    await chat.send_poster()
    failed_card_id, notice = chat.outgoing[-1]
    assert notice.reply_markup is None and "/retry_request" in notice.text
    await chat.reply(11, "/retry_request", prompt_id=failed_card_id)
    second_failure_id, second_notice = chat.outgoing[-1]
    assert "Повтори /retry_request" in second_notice.text
    chat.before_request.side_effect = None
    await chat.reply(12, "/retry_request", prompt_id=failed_card_id)
    card_id, card = chat.outgoing[-1]
    assert card.reply_markup.inline_keyboard[0][0].callback_data == "source:confirm"
    await chat.click(card_id, "source:confirm")
    assert isinstance(chat.outgoing[-1][1], SendPhoto)
    draft_id = chat.preview_keyboard(chat.outgoing[-1][0]).inline_keyboard[0][0].callback_data.split(":", 1)[1]
    draft = await chat.database.get_draft(draft_id)
    assert {11, 12, failed_card_id, second_failure_id} <= set(draft.workflow_message_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled_on_recheck", [False, True])
async def test_failed_recheck_only_preserves_recovery_for_unchanged_card(chat, cancelled_on_recheck):
    url = "https://qtickets.ru/event/test"
    chat.services.parser.parse.return_value.event_url = None
    healthy = SourceEvent(provider="qtickets", source_url=url, artist="Артист", date="21 ноября", time="19:00",
                          venue_name="Клуб", event_status="eventscheduled")
    rechecked = healthy.model_copy(update={
        "event_status": "eventcancelled" if cancelled_on_recheck else "eventscheduled",
        "fetched_at": datetime.now(timezone.utc),
    })
    chat.services.sources.fetch.side_effect = [[healthy], [rechecked]]
    await chat.send_poster()
    link_prompt_id = chat.outgoing[-1][0]
    reject_notice = False

    async def fail_transition(method):
        if isinstance(method, SendMessage) and (
            isinstance(method.reply_markup, InlineKeyboardMarkup) or (reject_notice and "/retry_request" in method.text)
        ):
            raise TelegramNetworkError(method, "next step not sent")

    chat.before_request.side_effect = fail_transition
    await chat.reply(11, url, prompt_id=link_prompt_id)
    retry_id, retry_notice = chat.outgoing[-1]
    assert "/retry_request" in retry_notice.text
    reject_notice = True
    await chat.reply(12, url, prompt_id=link_prompt_id)
    chat.before_request.side_effect = None
    await chat.reply(13, "/retry_request", prompt_id=retry_id)
    card_id, card = chat.outgoing[-1]
    if isinstance(card.reply_markup, InlineKeyboardMarkup):
        await chat.click(card_id, "source:confirm")
    if cancelled_on_recheck:
        assert "Нет карточки для повторной отправки" in card.text
        chat.agent.generate_event_post.assert_not_awaited()
    else:
        assert isinstance(chat.outgoing[-1][1], SendPhoto)


@pytest.mark.asyncio
async def test_retry_card_cannot_resume_request_during_interrupted_cancellation(chat):
    active = SourceEvent(
        provider="qtickets", source_url="https://qtickets.ru/event/test",
        date="21 ноября", time="18:00", venue_name="Клуб", event_status="eventscheduled",
    )
    chat.services.images.delete_photo = Mock()
    chat.services.sources.fetch.return_value = [active, active.model_copy(update={"event_status": "conflicting"})]
    await chat.send_poster()
    choice_id, _ = chat.outgoing[-1]

    async def fail_inline(method):
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, InlineKeyboardMarkup):
            raise TelegramNetworkError(method, "confirmation not delivered")

    chat.before_request.side_effect = fail_inline
    await chat.click(choice_id, "source:pick:0")
    retry_id, notice = chat.outgoing[-1]
    assert "/retry_request" in notice.text and await chat.database.request_for_prompt(42, retry_id) == 10

    async def fail_cleanup(method):
        if isinstance(method, DeleteMessages):
            raise TelegramNetworkError(method, "could not delete")

    chat.before_request.side_effect = fail_cleanup
    await chat.click(choice_id, "source:cancel")
    chat.services.images.delete_photo.assert_called_once()
    chat.before_request.side_effect = None
    await chat.reply(11, "/retry_request", prompt_id=retry_id)
    state = chat.dispatcher.fsm.get_context(chat.bot, chat_id=42, user_id=42, destiny="poster:10")
    assert await state.get_state() == EventStates.cancelling.state
    assert (await state.get_data())["card_retry"] is None
    assert not any(isinstance(method, SendPhoto) for _, method in chat.outgoing)
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.click(choice_id, "source:cancel")
    assert await state.get_state() is None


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
        markup = chat.preview_keyboard(chat.outgoing[-1][0])
        assert [row[0].text for row in markup.inline_keyboard] == [
            "1 декабря · 18:00", "1 декабря · 21:00", "⬅️ Прошлый этап", "❌ Отмена",
        ]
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
    markup = chat.preview_keyboard(chat.outgoing[-1][0])
    assert [row[0].text for row in markup.inline_keyboard] == [
        "1 декабря · Зал А", "1 декабря · Зал Б", "⬅️ Прошлый этап", "❌ Отмена",
    ]
    card_id = chat.outgoing[-1][0]

    async def lose_button_removal_reply(method):
        if isinstance(method, EditMessageReplyMarkup) and method.message_id == card_id and not method.reply_markup:
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = lose_button_removal_reply
    await chat.click(card_id, "source:pick:1")
    prompt_id, prompt = chat.outgoing[-1]
    assert "Зал Б" in prompt.text and "Пришли точное время" in prompt.text
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.send(11, text="21:00", reply_to_message={**chat.message_fields, "message_id": prompt_id})
    assert "Время: 21:00" in chat.outgoing[-1][1].text
    assert "Место: Зал Б" in chat.outgoing[-1][1].text


@pytest.mark.asyncio
@pytest.mark.parametrize("intake_venue", [True, False])
async def test_yandex_time_is_reconfirmed_after_venue_conflict(chat, venue_service, intake_venue):
    url = "https://afisha.yandex.ru/event/test"
    venue = Venue(key="a", name="Зал А", address="Улица А, 1")
    await chat.database.insert_city_venue("Иркутск", venue)
    await chat.database.insert_city_venue("Иркутск", Venue(key="b", name="Зал Б", address="Улица Б, 2"))
    chat.services.venues = venue_service
    source = SourceEvent(
        provider="yandex_afisha", source_url=url, date="1 декабря", time="18:00",
        venue_name="Зал А", venue_address="Улица А, 1",
    )
    parsed = chat.services.parser.parse.return_value
    chat.services.parser.parse.return_value = parsed.model_copy(update={
        "date": "1.12", "venue": venue if intake_venue else None, "event_url": url,
    })
    chat.services.enrichment = EventEnrichmentService(venue_service)
    if intake_venue:
        chat.services.sources.fetch.return_value = [
            source, source.model_copy(update={"venue_name": "Зал Б", "venue_address": "Улица Б, 2", "time": "21:00"}),
        ]
        await chat.send_poster()
        await chat.click(chat.outgoing[-1][0], "source:pick:1")
        expected_venue = "Зал А"
    else:
        chat.services.sources.fetch.return_value = [source]
        await chat.send_poster()
        assert "Время: 18:00" in chat.outgoing[-1][1].text
        await chat.click(chat.outgoing[-1][0], "source:edit:venue")
        await chat.reply(11, "Зал Б")
        expected_venue = "Зал Б"
    assert f"«{expected_venue}»" in chat.outgoing[-1][1].text
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("source_address", "editor_date", "editor_venue"), [
    ("Улица, 1", "1 декабря 2026", False),
    ("Улица, 1", "1 декабря 2026", True),
    ("Улица, 7", "1 декабря 2027", True),
])
async def test_yandex_source_time_requires_matching_address_and_year(
    chat, venue_service, source_address, editor_date, editor_venue,
):
    url = "https://afisha.yandex.ru/event/test"
    html = f"""
    <meta property="og:title" content="Концерт 1 декабря 2026">
    <script type="application/ld+json">
      {{"@type":"Event","name":"Концерт","location":{{"name":"Клуб","address":"{source_address}"}},
        "regularity":{{"singleShowtime":"2026-12-01T18:00:00"}}}}
    </script>"""
    venue = Venue(key="club", name="Клуб", address="Улица, 7")
    await chat.database.insert_city_venue("Иркутск", venue)
    parsed = chat.services.parser.parse.return_value
    chat.services.parser.parse.return_value = parsed.model_copy(update={
        "date": editor_date, "venue": venue if editor_venue else None, "event_url": url,
    })
    chat.services.sources.fetch.return_value = parse_event_page(url, html)
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.asyncio
async def test_old_footer_and_selected_caption_survive_template_change_and_lost_verification_reply(chat, database):
    old_template = TemplateData(
        captured_at=datetime.now(timezone.utc),
        footer=RichFragment(text="🎵 Старый футер", entities=[
            StoredEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id="123"),
        ]),
    )
    chat.services.templates.load.return_value = old_template
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview_id, preview = chat.outgoing[-1]
    draft_id = chat.preview_keyboard(preview_id).inline_keyboard[0][0].callback_data.split(":", 1)[1]
    await chat.click(preview_id, f"edit:{draft_id}")
    chat.services.templates.load.return_value = old_template.model_copy(update={"footer": RichFragment(text="Новый футер")})
    await chat.reply(11, preview.caption.replace("21 ноября", "23 ноября"))
    _, edited = chat.outgoing[-1]
    assert isinstance(edited, SendPhoto) and "23 ноября" in edited.caption
    emoji = next(entity for entity in edited.caption_entities if entity.type == "custom_emoji")
    assert emoji.custom_emoji_id == "123"
    assert emoji.offset == utf16_length(edited.caption[:edited.caption.index("🎵")])

    async def lose_remove_buttons_reply(method):
        if isinstance(method, EditMessageReplyMarkup) and method.message_id == preview_id and method.reply_markup is None:
            chat.before_request.side_effect = None
            raise TelegramNetworkError(method, "Telegram removed buttons before the connection dropped")

    chat.before_request.side_effect = lose_remove_buttons_reply
    await chat.click(preview_id, f"verify:{draft_id}", caption=preview.caption)
    stored = await database.get_draft(draft_id)
    assert stored.status != DraftStatus.VERIFIED and stored.verification_caption_text == preview.caption
    assert "/retry_verification" in chat.requests[-1].text
    await database.close()
    await database.connect()
    await database.initialize()
    await chat.send(12, text="/retry_verification")
    notice_id, notice = chat.outgoing[-1]
    await chat.click(notice_id, notice.reply_markup.inline_keyboard[0][0].callback_data)
    stored = await database.get_draft(draft_id)
    assert stored.verified_message_id == preview_id
    assert stored.status == DraftStatus.VERIFIED and stored.caption_text == preview.caption


@pytest.mark.asyncio
async def test_missing_selected_preview_releases_claim_before_any_deletion(chat, database):
    draft = await chat.create_draft([10, 20, 21])
    await database.update_draft_caption(draft.id, "Резервная версия")

    async def refuse_deleted_selection(method):
        if isinstance(method, EditMessageReplyMarkup) and method.message_id == 20:
            raise TelegramBadRequest(method, "message to edit not found")

    chat.before_request.side_effect = refuse_deleted_selection
    await chat.click(20, f"verify:{draft.id}", caption="Пропавшая версия")
    assert "Выбери другое превью" in chat.requests[-1].text
    assert not any(isinstance(method, DeleteMessages) for method in chat.requests)
    stored = await database.get_draft(draft.id)
    assert stored.verified_message_id is None and stored.caption_text == "Резервная версия"
    assert await database.pending_verifications(42) == []
    await chat.click(21, f"verify:{draft.id}", caption="Резервная версия")
    stored = await database.get_draft(draft.id)
    assert (stored.status, stored.verified_message_id, stored.caption_text) == (DraftStatus.VERIFIED, 21, "Резервная версия")


@pytest.mark.asyncio
async def test_verification_removes_all_retry_cards_added_after_cleanup_started(chat, database):
    draft = await chat.create_draft([10, 20, 21])

    async def interrupt_cleanup(method):
        if isinstance(method, DeleteMessages):
            chat.before_request.side_effect = None
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = interrupt_cleanup
    await chat.click(20, f"verify:{draft.id}", caption="Выбранная версия")
    assert (await database.get_draft(draft.id)).verification_cleanup.remaining_message_ids == [10, 21]
    await chat.send(11, text="/retry_verification")
    first_retry_id, _ = chat.outgoing[-1]
    await chat.send(12, text="/retry_verification")
    second_retry_id, second = chat.outgoing[-1]
    await chat.click(second_retry_id, second.reply_markup.inline_keyboard[0][0].callback_data)
    deleted = [method.message_ids for method in chat.requests if isinstance(method, DeleteMessages)]
    assert deleted[-1] == [10, 21, first_retry_id, second_retry_id]
    assert (await database.get_draft(draft.id)).status == DraftStatus.VERIFIED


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
    assert preview.reply_markup is None
    button = chat.preview_keyboard(preview_id).inline_keyboard[1][0]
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
    assert invitation.reply_markup.inline_keyboard[-1][0].callback_data == f"cancel_edit:{draft_a.id}"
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
@pytest.mark.parametrize("footer_end", ["", "\u00a0"])
async def test_manual_edit_keeps_ticket_and_footer_links_separate(chat, ticket_line, footer_end):
    draft = await chat.create_draft([10, 20])
    channel_url = "https://t.me/example_channel"
    template = TemplateData(
        captured_at=datetime.now(timezone.utc),
        footer=RichFragment(text="🙂 Канал здесь" + footer_end, entities=[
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
    assert "одну строку с билетами" in correction.text
    assert correction.reply_markup.inline_keyboard[-1][0].callback_data == f"cancel_edit:{draft.id}"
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
@pytest.mark.parametrize("artist_changed", [False, True])
async def test_manual_regeneration_drops_original_source_context_only_if_event_changed(chat, database, artist_changed):
    draft = await chat.create_draft([10, 20])
    copy_from_source = "Альбом группы А"
    await database.connection.execute(
        "UPDATE drafts SET source_description=?,age_restriction='16+',source_fields_json=? WHERE id=?",
        (copy_from_source, json.dumps(["description", "age_restriction"]), draft.id),
    )
    await database.connection.commit()
    template = await chat.services.templates.load()
    original = PostBuilder().build(draft, template).text
    manual = original.replace("АРТИСТ", "ДРУГАЯ ГРУППА") if artist_changed else original.replace("Описание!", "Новый текст!")
    await chat.click(20, f"edit:{draft.id}")
    await chat.reply(21, manual)
    await chat.click(chat.outgoing[-1][0], f"regen:{draft.id}")
    event = chat.agent.regenerate_description.call_args.args[0].event
    assert event.source_description == (None if artist_changed else copy_from_source)
    assert event.age_restriction == (None if artist_changed else "16+")


@pytest.mark.asyncio
async def test_freeform_caption_disables_regeneration_even_from_old_preview(chat, database):
    draft = await chat.create_draft([10, 20], date="1 декабря")
    await chat.click(20, f"edit:{draft.id}")
    caption = "Концерт в новом зале\nВстречаемся 9 декабря.\n\nБилеты здесь"
    await chat.send(22, text=caption, reply_to_message={
        **chat.message_fields, "message_id": chat.outgoing[-1][0],
    })
    preview_id, preview = chat.outgoing[-2]
    _, notice = chat.outgoing[-1]
    assert preview.reply_markup is None
    actions = [button.callback_data for row in chat.preview_keyboard(preview_id).inline_keyboard for button in row]
    assert f"regen:{draft.id}" not in actions
    assert "не удалось надёжно выделить описание" in notice.text

    await chat.click(20, f"regen:{draft.id}")
    answer = chat.requests[-1]
    assert isinstance(answer, AnswerCallbackQuery) and answer.show_alert and answer.text == notice.text
    chat.agent.regenerate_description.assert_not_awaited()
    assert not any(isinstance(method, EditMessageCaption) for method in chat.requests)
    assert (await database.get_draft(draft.id)).caption_text == caption


@pytest.mark.asyncio
async def test_generation_failure_keeps_facts_across_database_reopen_and_clears_routes(chat, database):
    result = chat.agent.generate_event_post.return_value
    chat.agent.generate_event_post.side_effect = [AgentResponseError("temporary"), result]
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:edit:date")
    await chat.reply(11, "24 ноября 20:45")
    card_id = chat.outgoing[-1][0]
    await chat.click(card_id, "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    draft = await database.get_draft(draft_id)
    assert draft.status == DraftStatus.PENDING_GENERATION
    assert (draft.generation_request.date, draft.generation_request.time) == ("24 ноября", "20:45")
    assert await database.request_for_prompt(42, card_id) is None
    await database.close()
    await database.connect()
    await database.initialize()
    await chat.send(12, text="/retry_preview")
    notice_id, notice = chat.outgoing[-1]
    await chat.click(notice_id, notice.reply_markup.inline_keyboard[0][0].callback_data)
    assert "Время: 20:45" in chat.outgoing[-1][1].caption
    assert (await database.get_draft(draft_id)).generation_request is None


@pytest.mark.asyncio
async def test_long_caption_opens_actionable_manual_reply(chat):
    chat.services.builder = PostBuilder(caption_limit=126)
    chat.agent.regenerate_description.return_value = chat.agent.generate_event_post.return_value
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    _, prompt = chat.outgoing[-1]
    assert "Пост слишком длинный" in prompt.text
    assert prompt.reply_markup.inline_keyboard[-1][0].callback_data.startswith("cancel_edit:")
    await chat.reply(11, "Артист в Иркутске\n\nКороткое описание.\n\nБилеты здесь")
    assert any(isinstance(method, SendPhoto) for _, method in chat.outgoing)


@pytest.mark.asyncio
async def test_rejected_first_generated_caption_can_be_corrected_after_restart(chat, database):
    template = chat.services.templates.load.return_value
    emoji = "🎟"
    template.footer = RichFragment(text=emoji + " Подписаться", entities=[
        StoredEntity(type="custom_emoji", offset=0, length=utf16_length(emoji), custom_emoji_id="123"),
    ])

    async def reject_photo(method):
        if isinstance(method, SendPhoto):
            raise TelegramBadRequest(method, "can't parse entities")

    chat.before_request.side_effect = reject_photo
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    attempt = next(method for method in chat.requests if isinstance(method, SendPhoto))
    draft = await database.get_draft(draft_id)
    assert draft.pending_preview.needs_correction and not draft.pending_preview.manual
    assert draft.pending_preview.text == attempt.caption
    assert [entity.model_dump(exclude_none=True) for entity in draft.pending_preview.entities] == [
        entity.model_dump(exclude_none=True) for entity in attempt.caption_entities
    ]
    await database.close()
    await database.connect()
    await database.initialize()
    chat.before_request.side_effect = None
    await chat.send(11, text="/retry_preview")
    card_id, card = chat.outgoing[-1]
    assert card.reply_markup.inline_keyboard[0][0].callback_data == f"edit:{draft_id}"
    await chat.click(card_id, f"edit:{draft_id}")
    await chat.reply(12, attempt.caption.replace("На сцене встретятся", "На сцене прозвучат"))
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto) and preview.caption.endswith(template.footer.text)
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [
        "https://example.com/event", "https://example.com/event",
    ]
    footer_entity = next(entity for entity in preview.caption_entities if entity.type == "custom_emoji")
    assert footer_entity.offset == utf16_length(preview.caption.removesuffix(template.footer.text))
    assert footer_entity.custom_emoji_id == "123"
    assert (await database.get_draft(draft_id)).status == DraftStatus.READY
    chat.agent.generate_event_post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_preview", [False, True])
async def test_rejected_manual_caption_stays_editable(chat, database, has_preview):
    if has_preview:
        draft = await chat.create_draft([10, 20])
        draft_id = draft.id
        await chat.click(20, f"edit:{draft_id}")
    else:
        chat.services.builder = PostBuilder(caption_limit=126)
        chat.agent.regenerate_description.return_value = chat.agent.generate_event_post.return_value
        await chat.send_poster()
        await chat.click(chat.outgoing[-1][0], "source:confirm")
        (draft_id, _), = await database.pending_deliveries(42)

    async def reject_photo(method):
        if isinstance(method, SendPhoto):
            raise TelegramBadRequest(method, "caption entities are invalid")

    chat.before_request.side_effect = reject_photo
    rejected = "Артист в Иркутске\n\nНовый текст.\n\nБилеты здесь"
    await chat.reply(30, rejected)
    rejection_prompt, notice = chat.outgoing[-1]
    assert notice.reply_markup.inline_keyboard[-1][0].callback_data == f"cancel_edit:{draft_id}"
    draft = await database.get_draft(draft_id)
    assert draft.pending_preview.text == rejected and draft.pending_preview.needs_correction
    if has_preview:
        await chat.send(31, text="/retry_preview")
        card_id, card = chat.outgoing[-1]
        assert card.reply_markup.inline_keyboard[0][0].callback_data == f"edit:{draft_id}"
        await chat.click(card_id, f"edit:{draft_id}")
        rejection_prompt = chat.outgoing[-1][0]
    chat.before_request.side_effect = None
    corrected = rejected.replace("Новый текст", "Исправленный текст")
    await chat.reply(32, corrected, prompt_id=rejection_prompt)
    draft = await database.get_draft(draft_id)
    assert draft.status == DraftStatus.READY and draft.caption_text == corrected


@pytest.mark.asyncio
async def test_failed_first_generation_can_be_deleted_from_retry_card(chat, database):
    chat.agent.generate_event_post.side_effect = AgentResponseError("temporary")
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await database.pending_deliveries(42)
    card_id, card = chat.outgoing[-1]
    action = card.reply_markup.inline_keyboard[-1][0].callback_data
    assert action == f"discard_pending:{draft_id}"
    await chat.click(card_id, action)
    assert await database.get_draft(draft_id) is None
    assert not any(isinstance(method, SendPhoto) for method in chat.requests)


@pytest.mark.asyncio
async def test_manual_photo_has_no_actions_until_recorded_and_can_be_retried(chat, database):
    draft = await chat.create_draft([10, 20])
    await chat.click(20, f"edit:{draft.id}")
    attempts = []

    async def lose_first_reply(method):
        if isinstance(method, SendPhoto):
            attempts.append(method)
            if len(attempts) == 1:
                raise TelegramNetworkError(method, "Telegram accepted the photo but the response was lost")

    chat.before_request.side_effect = lose_first_reply
    caption = "Артист в Иркутске\n\nКороткое описание.\n\nБилеты здесь"
    await chat.reply(11, caption)
    saved = await database.get_draft(draft.id)
    assert saved.status == DraftStatus.PENDING_DELIVERY and saved.pending_preview.text == caption
    assert saved.pending_preview.message_id is None
    notice_id = chat.outgoing[-1][0]
    await chat.click(notice_id, f"deliver:{draft.id}")
    assert len(attempts) == 2 and all(method.reply_markup is None for method in attempts)
    assert attempts[0].caption_entities == attempts[1].caption_entities
    assert (await database.get_draft(draft.id)).caption_text == caption


@pytest.mark.asyncio
async def test_verification_uses_saved_caption_when_simultaneous_callback_carries_old_text(chat, database):
    draft = await chat.create_draft([10, 20])
    model_started, release_model = asyncio.Event(), asyncio.Event()
    result = chat.agent.regenerate_description.return_value

    async def wait_for_model(request):
        model_started.set()
        await release_model.wait()
        return result

    chat.agent.regenerate_description.side_effect = wait_for_model
    regen = asyncio.create_task(chat.click(20, f"regen:{draft.id}"))
    await asyncio.wait_for(model_started.wait(), 2)
    verify = asyncio.create_task(chat.click(20, f"verify:{draft.id}", caption="Устаревшая подпись"))
    await asyncio.sleep(0)
    release_model.set()
    await asyncio.gather(regen, verify)
    updated, = [method for method in chat.requests if isinstance(method, EditMessageCaption)]
    stored = await database.get_draft(draft.id)
    assert stored.status == DraftStatus.VERIFIED and stored.caption_text == updated.caption


@pytest.mark.asyncio
@pytest.mark.parametrize(("telegram_applied_edit", "lost_removal_reply"), [(False, False), (True, False), (True, True)])
async def test_verification_reads_live_caption_after_regeneration_response_is_lost(
    chat, database, monkeypatch, telegram_applied_edit, lost_removal_reply,
):
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview_id, photo = chat.outgoing[-1]
    draft_id = chat.preview_keyboard(preview_id).inline_keyboard[0][0].callback_data.split(":", 1)[1]
    visible_caption = photo.caption
    markup = chat.preview_keyboard(preview_id)
    lost_once = False

    async def telegram(bot, method, **kwargs):
        nonlocal visible_caption, markup, lost_once
        if isinstance(method, EditMessageCaption):
            if telegram_applied_edit:
                visible_caption = method.caption
            raise TelegramNetworkError(method, "response lost")
        if isinstance(method, EditMessageReplyMarkup) and method.message_id == preview_id:
            if method.reply_markup == markup:
                raise TelegramBadRequest(method, "message is not modified")
            markup = method.reply_markup
            if lost_removal_reply and not lost_once and markup is None:
                lost_once = True
                raise TelegramNetworkError(method, "markup response lost")
            return Message.model_validate({**chat.message_fields, "message_id": preview_id, "caption": visible_caption})
        return await chat.make_request(bot, method, **kwargs)

    monkeypatch.setattr(chat.bot.session, "make_request", telegram)
    await chat.click(preview_id, f"regen:{draft_id}", caption=photo.caption)
    await database.close()
    await database.connect()
    await database.initialize()
    draft = await database.get_draft(draft_id)
    assert "Другой вариант!" in draft.unconfirmed_preview_edits[preview_id]
    await chat.click(preview_id, f"verify:{draft_id}", caption=photo.caption)
    if lost_removal_reply:
        assert (await database.get_draft(draft_id)).status != DraftStatus.VERIFIED
        assert not any(isinstance(method, DeleteMessages) for method in chat.requests)
        await chat.send(31, text="/retry_verification")
        await chat.click(chat.outgoing[-1][0], f"verify_retry:{draft_id}")
    draft = await database.get_draft(draft_id)
    assert draft.status == DraftStatus.VERIFIED and draft.caption_text == visible_caption
    assert not draft.unconfirmed_preview_edits
    assert markup is None


@pytest.mark.asyncio
async def test_manual_caption_survives_invalid_poster_and_replacement(chat, database):
    draft = await chat.create_draft([10, 20])

    async def reject_old_photo(method):
        if isinstance(method, SendPhoto) and method.photo == "file":
            raise TelegramBadRequest(method, "wrong file identifier")

    chat.before_request.side_effect = reject_old_photo
    await chat.click(20, f"edit:{draft.id}")
    caption = "Артист\n\nНовый текст.\n\nБилеты здесь"
    await chat.reply(21, caption)
    prepared = (await database.get_draft(draft.id)).pending_preview
    assert prepared.text == caption and prepared.needs_photo and not prepared.needs_correction
    await chat.send(22, text="/retry_preview")
    card_id, card = chat.outgoing[-1]
    assert card.reply_markup.inline_keyboard[0][0].callback_data == f"poster:{draft.id}"
    await chat.click(card_id, f"poster:{draft.id}")
    prompt_id = chat.outgoing[-1][0]
    await chat.send(23, photo=[{"file_id": "new", "file_unique_id": "unique", "width": 1, "height": 1}],
                    reply_to_message={**chat.message_fields, "message_id": prompt_id})
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto) and (preview.photo, preview.caption) == ("new", caption)
    stored = await database.get_draft(draft.id)
    assert stored.status == DraftStatus.READY and stored.caption_text == caption and 23 in stored.workflow_message_ids
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_preview_notice_is_tracked_before_concurrent_delivery_and_verification(chat):
    async def reject_first_delivery(method):
        if isinstance(method, SendPhoto):
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = reject_first_delivery
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    (draft_id, _), = await chat.database.pending_deliveries(42)
    initial_notice_id = chat.outgoing[-1][0]
    sending_notice, finish_notice = asyncio.Event(), asyncio.Event()

    async def pause_notice(method):
        if isinstance(method, SendMessage) and method.text.startswith("Готовое превью"):
            sending_notice.set()
            await finish_notice.wait()

    chat.before_request.side_effect = pause_notice
    listing = asyncio.create_task(chat.send(11, text="/retry_preview"))
    await asyncio.wait_for(sending_notice.wait(), 2)
    delivering = asyncio.create_task(chat.click(initial_notice_id, f"deliver:{draft_id}"))
    await asyncio.sleep(0)
    assert not delivering.done()
    finish_notice.set()
    await asyncio.gather(listing, delivering)
    new_notice_id, _ = chat.outgoing[-2]
    preview_id, preview = chat.outgoing[-1]
    assert isinstance(preview, SendPhoto)
    await chat.click(preview_id, f"verify:{draft_id}", caption=preview.caption)
    assert any(isinstance(method, DeleteMessages) and new_notice_id in method.message_ids for method in chat.requests)


@pytest.mark.asyncio
async def test_draft_deletion_can_resume_and_tracks_all_versions(chat, database):
    draft = await chat.create_draft([10, 20, 21])

    async def reject_first_delete(method):
        if isinstance(method, DeleteMessages):
            chat.before_request.side_effect = None
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = reject_first_delete
    await chat.click(21, f"delete:{draft.id}")
    assert (await database.get_draft(draft.id)).status == DraftStatus.DELETING
    await chat.send(11, text="/retry_delete")
    notice_id, notice = chat.outgoing[-1]
    await chat.click(notice_id, notice.reply_markup.inline_keyboard[0][0].callback_data)
    assert await database.get_draft(draft.id) is None
    assert [method.message_ids for method in chat.requests if isinstance(method, DeleteMessages)] == [
        [10, 20, 21], [10, 20, 21, notice_id],
    ]


@pytest.mark.asyncio
async def test_poster_download_log_omits_url_and_token(chat, caplog):
    secret = "123:test-secret"
    url = URL(f"https://api.telegram.org/file/bot{secret}/poster")
    headers = CIMultiDictProxy(CIMultiDict())
    chat.services.images.save_photo.side_effect = ClientResponseError(
        RequestInfo(url, "GET", headers, url), (), status=404, message="Not Found",
    )
    await chat.send_poster()
    assert "ClientResponseError (HTTP 404)" in caplog.text
    assert secret not in caplog.text and "api.telegram.org" not in caplog.text
    assert "Не получилось скачать" in chat.outgoing[-1][1].text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    "https://schema.org/EventCancelled", "https://schema.org/EventPostponed", {"@id": "https://schema.org/EventCancelled"},
])
async def test_unavailable_event_requires_another_ticket_link(chat, venue_service, status):
    url = "https://qtickets.ru/event/test"
    item = {"@type": "Event", "name": "Артист", "eventStatus": status,
            "startDate": "2026-11-21T19:00:00+08:00"}
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = parse_event_page(
        url, f'<script type="application/ld+json">{json.dumps(item)}</script>',
    )
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    card_id, card = chat.outgoing[-1]
    assert "Пришли ссылку на действующий сеанс" in card.text
    assert [row[0].callback_data for row in chat.preview_keyboard(card_id).inline_keyboard] == [
        "source:change_url", "source:back", "source:cancel",
    ]
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("active_status", ["EventScheduled", None])
@pytest.mark.parametrize("cancelled_location", [{"name": "Клуб", "address": "ул. Ленина, 1"}, None])
@pytest.mark.parametrize("cancelled_start", ["19:00:00+08:00", "11:00:00Z"])
async def test_qtickets_duplicate_cannot_offer_a_cancelled_session_as_active(
    chat, active_status, cancelled_location, cancelled_start,
):
    url = "https://qtickets.ru/event/test"
    item = {"@type": "Event", "@id": "#concert", "name": "Артист", "startDate": "2026-11-21T19:00:00+08:00",
            "location": {"name": "Клуб", "address": "ул. Ленина, 1"}}
    payload = [{**item, "eventStatus": active_status}, {
        **item, "location": cancelled_location, "eventStatus": "EventCancelled",
        "startDate": f"2026-11-21T{cancelled_start}",
    }]
    events = parse_event_page(url, f'<script type="application/ld+json">{json.dumps(payload)}</script>')
    event, = events
    assert event.event_status == ("conflicting" if active_status else "eventcancelled")
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = events
    await chat.send_poster()
    card_id, card = chat.outgoing[-1]
    assert "Пришли ссылку на действующий сеанс" in card.text
    assert [row[0].callback_data for row in chat.preview_keyboard(card_id).inline_keyboard] == [
        "source:change_url", "source:back", "source:cancel",
    ]
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_address", [False, True])
async def test_afisha_status_checks_equivalent_street_only_for_the_same_address(chat, same_address):
    start = "2026-11-21T19:00:00+08:00"
    url = "https://afisha.ru/concert/test/?priorityDates=session"
    item = {"@type": "MusicEvent", "name": "Тест", "startDate": start}
    cancelled_address = "ул. Ленина, 1" if same_address else "ул. Ленина, 2"
    events = parse_event_page(url, afisha_session_page(start, items=[
        {**item, "eventStatus": "EventScheduled", "location": {"name": "Клуб", "address": "улица Ленина, 1"}},
        {**item, "eventStatus": "EventCancelled", "location": {"name": "Клуб", "address": cancelled_address}},
    ]))
    chat.services.parser.parse.return_value.event_url = url
    chat.services.parser.parse.return_value.artist = "Тест"
    chat.services.sources.fetch.return_value = events
    await chat.send_poster()
    card_id, card = chat.outgoing[-1]
    if same_address:
        assert "противоречивые статусы" in card.text
        chat.agent.generate_event_post.assert_not_awaited()
    else:
        await chat.click(card_id, "source:confirm")
        assert isinstance(chat.outgoing[-1][1], SendPhoto)


@pytest.mark.asyncio
@pytest.mark.parametrize("address,venue_name,blocked", [
    ("пр. Мира, 1", "Клуб", True), ("пр-т Мира, 1", "Клуб", True),
    ("проспект Мира, 1", None, True), ("проспект Мира, 1", "Другой зал", False),
    ("проезд Мира, 1", "Клуб", False), ("проспект Мира, 2", "Клуб", False),
    ("проспект Мира, 1, зал 2", "Клуб", False), ("г. Ангарск, пр. Мира, 1", None, False),
])
async def test_afisha_status_matches_street_aliases_and_address_only_evidence(chat, address, venue_name, blocked):
    start = "2026-11-21T19:00:00+08:00"
    url = "https://afisha.ru/concert/test/?priorityDates=session"
    venue = "Клуб"
    schedule = [{"Name": "Артист", "Place": {"Name": venue, "Address": "г. Иркутск, проспект Мира, 1"},
                 "Sessions": [{"DateTime": start, "Url": "/concert/test/?priorityDates=session"}]}]
    item = {"@type": "MusicEvent", "name": "Артист", "startDate": start, "eventStatus": "EventCancelled",
            "location": {"name": venue_name, "address": address}}
    events = parse_event_page(url, afisha_page(schedule, [item]))
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = events
    await chat.send_poster()
    card_id, card = chat.outgoing[-1]
    if blocked:
        assert "отменённым" in card.text
        chat.agent.generate_event_post.assert_not_awaited()
    else:
        await chat.click(card_id, "source:confirm")
        assert isinstance(chat.outgoing[-1][1], SendPhoto)


@pytest.mark.asyncio
async def test_status_conflict_in_other_session_keeps_choice_and_ticket_url(chat, venue_service):
    url = "https://qtickets.ru/event/test?aff=exact!"
    base = {"@type": "MusicEvent", "name": "Артист", "location": {"name": "Клуб", "address": "Улица, 1"},
            "eventStatus": "EventScheduled"}
    first = {**base, "@id": "#first", "startDate": "2026-11-21T19:00:00+08:00"}
    second = {**base, "@id": "#second", "startDate": "2026-11-22T19:00:00+08:00"}
    events = parse_event_page(url, '<script type="application/ld+json">' + json.dumps([
        first, second, {**second, "eventStatus": "EventCancelled"},
    ]) + '</script>')
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = events
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    choice_id, card = chat.outgoing[-1]
    assert "Выбери нужный" in card.text
    await chat.click(choice_id, "source:pick:1")
    assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.click(choice_id, "source:pick:0")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert "Дата: 21 ноября" in preview.caption
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [url, url]


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_after_choice", [False, True])
@pytest.mark.parametrize("blocked_time", [None, "19:00"])
async def test_effective_event_cannot_match_blocked_sibling_after_selection_or_edit(
    chat, venue_service, edit_after_choice, blocked_time,
):
    url = "https://qtickets.ru/event/test?aff=exact!"
    venue = Venue(key="club", name="Клуб", address="ул. Ленина, 7")
    parsed = chat.services.parser.parse.return_value
    chat.services.parser.parse.return_value = parsed.model_copy(update={
        "event_url": url, "date": "22 ноября" if edit_after_choice else "21 ноября",
        "time": "19:00", "time_explicit": True, "venue": venue,
    })
    chat.services.enrichment = EventEnrichmentService(venue_service)
    active = SourceEvent(provider="qtickets", source_url=url, artist="Артист", date="22 ноября", time="19:00",
                         venue_name=venue.name, venue_address=venue.address, event_status="eventscheduled")
    blocked = active.model_copy(update={"date": "21 ноября", "time": blocked_time, "event_status": "eventcancelled"})
    chat.services.sources.fetch.return_value = [active, blocked]
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:pick:0")
    if edit_after_choice:
        assert "Дата: 22 ноября" in chat.outgoing[-1][1].text
        await chat.click(chat.outgoing[-1][0], "source:edit:date")
        await chat.reply(11, "21 ноября, 19:00")

    blocked_prompt = chat.outgoing[-1][1]
    assert "недоступным сеансом" in blocked_prompt.text
    assert blocked_prompt.reply_markup.inline_keyboard[-1][0].callback_data == "source:cancel"
    chat.agent.generate_event_post.assert_not_awaited()

    await chat.reply(12, "22 ноября, 19:00")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto) and "Дата: 22 ноября" in preview.caption and "Время: 19:00" in preview.caption
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [url, url]


@pytest.mark.asyncio
@pytest.mark.parametrize("date,time,venue_name,address,active_date,blocked_time", [
    ("21 ноября", "20:00", "Клуб", "ул. Ленина, 7", "22 ноября", "19:00"),
    ("21 ноября", "19:00", "Другая сцена", "ул. Ленина, 7", "22 ноября", "19:00"),
    ("21 ноября", "19:00", "Клуб", "ул. Ленина, 8", "22 ноября", "19:00"),
    ("21 ноября 2027", "19:00", "Клуб", "ул. Ленина, 7", "22 ноября", "19:00"),
    ("21 ноября", "19:00", "Клуб", "ул. Ленина, 7", "21 ноября", None),
])
async def test_independent_editor_slot_keeps_explicit_facts_after_source_choice(
    chat, venue_service, date, time, venue_name, address, active_date, blocked_time,
):
    url = "https://qtickets.ru/event/test?aff=exact!"
    parsed = chat.services.parser.parse.return_value
    chat.services.parser.parse.return_value = parsed.model_copy(update={
        "event_url": url, "date": date, "time": time, "time_explicit": True,
        "venue": Venue(key="editor", name=venue_name, address=address),
    })
    chat.services.enrichment = EventEnrichmentService(venue_service)
    active = SourceEvent(provider="qtickets", source_url=url, artist="Артист", date=active_date, date_year=2026, time="19:00",
                         venue_name="Клуб", venue_address="улица Ленина, 7", event_status="eventscheduled")
    blocked = active.model_copy(update={"date": "21 ноября", "time": blocked_time, "event_status": "eventcancelled"})
    chat.services.sources.fetch.return_value = [active, blocked]
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:pick:0")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto)
    assert all(line in preview.caption for line in (f"Дата: {date}", f"Время: {time}", f"Место: {venue_name}", f"Адрес площадки: {address}"))


@pytest.mark.asyncio
async def test_mixed_afisha_alternatives_still_require_the_selected_direct_link(chat, venue_service):
    base = "https://afisha.ru/concert/test/"
    valid = SourceEvent(provider="afisha", source_url=base, date="21 ноября", time="19:00", venue_name="Клуб",
                        session_key=("/concert/test", "active!"))
    blocked = valid.model_copy(update={"time": "21:00", "event_status": "conflicting", "session_key": ("/concert/test", "blocked")})
    direct = base + "?priorityDates=active!"
    chat.services.enrichment = EventEnrichmentService(venue_service)
    chat.services.sources.fetch.side_effect = [SourceSessionUnavailable([valid, blocked]), SourcePageError("offline"), [valid]]
    await chat.send_poster()
    choice_id, card = chat.outgoing[-1]
    assert "выбери другой сеанс" in card.text
    await chat.click(choice_id, "source:pick:1")
    assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    await chat.click(choice_id, "source:pick:0")
    assert "Пришли ссылку именно на выбранный сеанс" in chat.outgoing[-1][1].text
    await chat.reply(11, base + "?priorityDates=wrong")
    assert "Не удалось проверить событие по ссылке" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()
    await chat.reply(12, direct)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto)
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [direct, direct]


@pytest.mark.asyncio
@pytest.mark.parametrize("safe_venue,safe_time", [("Клуб", "21:00"), ("Другая сцена", "19:00")])
async def test_shared_source_conflict_blocks_plausible_options_and_keeps_independent_ones(chat, safe_venue, safe_time):
    url = "https://afisha.yandex.ru/event/test"

    def record(identifier, clock, venue, address, status):
        return {"@type": "MusicEvent", "name": "Артист", "@id": identifier, "eventStatus": status,
                "location": {"name": venue, "address": address},
                "regularity": {"singleShowtime": "2026-11-21T" + clock}}

    items = [
        record(None, "11:00:00Z", "Клуб", "Ленина, 7", "EventCancelled"),
        record("#a", "19:00:00+08:00", "Клуб", "Ленина, 7", "EventScheduled"),
        record("#b", "19:00:00+08:00", "Клуб", "Ленина, 7", "EventScheduled"),
        record("#later", "21:00:00+08:00", "Клуб", "Ленина, 7", "EventScheduled"),
        record("#different", "19:00:00+08:00", "Другая сцена", "Мира, 1", "EventScheduled"),
    ]
    html = ('<meta property="og:title" content="Концерт 21 ноября 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    events = parse_event_page(url, html)
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = events
    await chat.send_poster()
    choice_id, card = chat.outgoing[-1]
    assert "Выбери нужный" in card.text
    for index, event in enumerate(events):
        if event.venue_name == "Клуб" and event.time != "21:00":
            await chat.click(choice_id, f"source:pick:{index}")
            assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    chat.agent.generate_event_post.assert_not_awaited()
    independent = next(index for index, event in enumerate(events) if (event.venue_name, event.time) == (safe_venue, safe_time))
    await chat.click(choice_id, f"source:pick:{independent}")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    assert isinstance(chat.outgoing[-1][1], SendPhoto)


@pytest.mark.asyncio
async def test_source_street_without_comma_still_checks_city(chat):
    url = "https://qtickets.ru/event/test"
    item = {"@type": "Event", "name": "Артист", "location": {"name": "Клуб", "address": "Ангарск ул. Ленина 7"}}
    chat.services.parser.parse.return_value.event_url = url
    chat.services.sources.fetch.return_value = parse_event_page(
        url, f'<script type="application/ld+json">{json.dumps(item)}</script>',
    )
    await chat.send_poster()
    notice = chat.outgoing[-1][1].text
    assert "Уточни город площадки" in notice and "Ангарск ул. Ленина 7" in notice
    await chat.reply(11, "Ангарск ул. Ленина 7")
    assert "Уточни город площадки" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed_age", [None, "16+"])
async def test_regeneration_uses_only_age_from_confirmed_source(chat, database, venue_service, confirmed_age):
    chat.agent.generate_event_post.return_value = chat.agent.generate_event_post.return_value.model_copy(
        update={"age_restriction": "18+"},
    )
    chat.services.sources.fetch.return_value[0].age_restriction = confirmed_age
    if confirmed_age:
        chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview_id, _ = chat.outgoing[-1]
    draft_id = chat.preview_keyboard(preview_id).inline_keyboard[0][0].callback_data.split(":", 1)[1]
    await chat.click(preview_id, f"regen:{draft_id}")
    request = chat.agent.regenerate_description.call_args.args[0]
    assert request.event.age_restriction == confirmed_age
    assert (await database.get_draft(draft_id)).age_restriction == confirmed_age


@pytest.mark.asyncio
async def test_known_venue_address_can_be_corrected_without_changing_name_or_directory(chat, venue_service):
    directory = venue_service.for_city("Иркутск")
    await directory.add_custom_venue("Клуб", "Улица, 1")
    chat.services.venues = venue_service
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:edit:address")
    for message_id, incomplete in ((11, "Не знаю"), (12, "Ленина"), (13, "улица Ленина")):
        await chat.reply(message_id, incomplete)
        assert "с номером дома" in chat.outgoing[-1][1].text
    await chat.reply(14, "ул. Новая, 12")
    await chat.click(chat.outgoing[-1][0], "venue:once")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert "Место: Клуб" in preview.caption and "Адрес площадки: ул. Новая, 12" in preview.caption
    assert [venue.address for venue in await directory.list_venues()] == ["Улица, 1"]


@pytest.mark.asyncio
async def test_impossible_date_is_rejected_at_intake_and_in_reply(chat, venue_service):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    await chat.send_poster(caption="Артист\n31.02.2026\nКлуб\nhttps://qtickets.ru/event/test")
    assert "Такой даты в календаре нет" in chat.outgoing[-1][1].text
    await chat.reply(11, "30 февраля 2026, 20:30")
    assert "Такой даты в календаре нет" in chat.outgoing[-1][1].text
    await chat.reply(12, "28.02.2026")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    assert "Дата: 28.02.2026" in chat.outgoing[-1][1].caption
    assert "Время: 20:30" in chat.outgoing[-1][1].caption


@pytest.mark.asyncio
async def test_editor_schedule_preserves_venue_and_asks_about_alternative_times(chat, venue_service):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    await chat.send_poster(caption="Артист\nКлуб\n21 ноября, двери 18:00, начало 19:30\nhttps://qtickets.ru/event/test")
    card_id, card = chat.outgoing[-1]
    assert "Время: 19:30" in card.text and "Место: Клуб" in card.text
    await chat.click(card_id, "source:edit:date")
    await chat.reply(11, "21 ноября, 18:00 или 20:00")
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    await chat.reply(12, "Время 19.05")
    assert "Дата: 21 ноября" in chat.outgoing[-1][1].text
    assert "Время: 19:05" in chat.outgoing[-1][1].text


@pytest.mark.asyncio
async def test_schedule_confirmation_keeps_time_when_editor_corrects_one_of_two_dates(chat, venue_service):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    await chat.send_poster(caption="Артист\nКлуб\n21–22 ноября в 20:30\nhttps://qtickets.ru/event/test")
    assert "Пришли одну точную дату" in chat.outgoing[-1][1].text
    await chat.reply(11, "22 ноября")
    card_id, card = chat.outgoing[-1]
    assert "Артист: Артист" in card.text and "Дата: 22 ноября" in card.text and "Время: 20:30" in card.text
    await chat.click(card_id, "source:edit:date")
    await chat.reply(12, "22 ноября, вход с 18:00 до 19:30")
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule", ["с 21 по 22 ноября в 19:30", "21–22 ноября в 19:30"])
async def test_shared_clock_for_a_date_range_does_not_require_a_second_answer(chat, venue_service, schedule):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    await chat.send_poster(caption=f"Артист\nКлуб\n{schedule}\nhttps://qtickets.ru/event/test")
    assert "Пришли одну точную дату" in chat.outgoing[-1][1].text
    await chat.reply(11, "21 ноября")
    card = chat.outgoing[-1][1]
    assert "Артист: Артист\n" in card.text
    assert "Дата: 21 ноября" in card.text and "Время: 19:30" in card.text


@pytest.mark.asyncio
async def test_numeric_date_range_requires_a_single_date_without_inventing_a_clock(chat, venue_service):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    await chat.send_poster(caption="Артист\nКлуб\n21.11-22.11\nhttps://qtickets.ru/event/test")
    assert "Пришли одну точную дату" in chat.outgoing[-1][1].text
    await chat.reply(11, "22.11")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    assert "Дата: 22.11" in chat.outgoing[-1][1].caption
    assert "Время: 19:00" in chat.outgoing[-1][1].caption


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,date,time", [
    ("19.05", "21 ноября", "19:05"), ("19.05.", "21 ноября", "19:05"), ("19:05", "21 ноября", "19:05"),
    ("21 ноября, 20:00", "21 ноября", "20:00"), ("22 ноября, 20:00", "22 ноября", "20:00"),
    ("22.11 в 19:00", "22.11", "19:00"), ("22.11 в 22:11", "22.11", "22:11"),
])
async def test_time_prompt_preserves_date_when_editor_supplies_a_clock(chat, venue_service, answer, date, time):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    await chat.send_poster(caption="Артист\nКлуб\n21 ноября, 18:30 или 20:30\nhttps://qtickets.ru/event/test")
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    await chat.reply(11, answer)
    card = chat.outgoing[-1][1]
    assert f"Дата: {date}" in card.text and f"Время: {time}" in card.text


@pytest.mark.asyncio
async def test_time_prompt_cannot_bind_a_date_ranges_clock_to_the_previous_date(chat, venue_service):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    await chat.send_poster(caption="Артист\nКлуб\n21 ноября, 18:30 или 20:30\nhttps://qtickets.ru/event/test")
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    await chat.reply(11, "с 22 по 23 ноября в 19:45")
    assert "Пришли одну точную дату" in chat.outgoing[-1][1].text
    await chat.reply(12, "22 ноября")
    card = chat.outgoing[-1][1]
    assert "Дата: 22 ноября" in card.text and "Время: 19:45" in card.text


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["32 ноября", "2026-02-30", "Дата: 22.13"])
async def test_invalid_explicit_date_is_reasked_then_iso_date_keeps_the_whole_value(chat, venue_service, invalid):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    await chat.send_poster(caption=f"Артист\nКлуб\n{invalid}\nhttps://qtickets.ru/event/test")
    assert "Такой даты в календаре нет" in chat.outgoing[-1][1].text
    await chat.reply(11, "2026-04-05")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    assert "Дата: 2026-04-05" in chat.outgoing[-1][1].caption


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, schedule", [
    ("intake", "21/11 в 25:00"), ("correction", "21/11 в 19:75"),
    ("intake", "21/11, начало 19:600"), ("intake", "21/11, начало 19:"),
])
async def test_invalid_editor_clock_requires_time_but_keeps_valid_date(chat, venue_service, mode, schedule):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    if mode == "intake":
        await chat.send_poster(caption=f"Артист\nКлуб\n{schedule}\nhttps://qtickets.ru/event/test")
    else:
        await chat.send_poster(caption="Артист\nКлуб\n20.11 в 18:30\nhttps://qtickets.ru/event/test")
        await chat.click(chat.outgoing[-1][0], "source:edit:date")
        await chat.reply(11, schedule)
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    await chat.reply(12, "20:00")
    assert "Артист: Артист\n" in chat.outgoing[-1][1].text
    assert "Дата: 21/11" in chat.outgoing[-1][1].text
    assert "Время: 20:00" in chat.outgoing[-1][1].text


@pytest.mark.asyncio
@pytest.mark.parametrize("entered,expected_time", [
    ("в 20:00", "20:00"), ("в 20 часов", "20:00"), ("в 8 вечера", "20:00"), ("в восемь вечера", "20:00"),
    ("в 20 часов 30 минут", "20:30"), ("в восемь часов тридцать минут вечера", "20:30"),
    ("в 20 часов 30 мин.", "20:30"), ("в 20 ч. 30 мин.", "20:30"),
    ("в 20 часов 65 минут", None), ("в половине девятого вечера", None),
    ("20:000", None), ("в 25 вечера", None), ("двери с 7 вечера до 8 вечера", None),
    ("в полдень", "12:00"), ("начало в полночь по местному времени", "00:00"),
    ("двери в полдень, начало в 20:00", "20:00"),
])
async def test_explicit_spoken_or_malformed_clock_is_never_defaulted_or_used_as_artist(chat, venue_service, entered, expected_time):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    url = "https://qtickets.ru/event/test?aff=exact!"
    chat.services.sources.fetch.side_effect = SourcePageError("offline")
    await chat.send_poster(caption=f"Артист\nКлуб\n21 ноября, {entered}\n{url}")
    if expected_time is None:
        assert "Пришли точное время" in chat.outgoing[-1][1].text
        chat.agent.generate_event_post.assert_not_awaited()
        await chat.reply(11, "20:00")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto) and f"Время: {expected_time or '20:00'}" in preview.caption
    assert chat.agent.generate_event_post.call_args.args[0].event.artist == "Артист"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,time", [("полдень", "12:00"), ("полночь", "00:00")])
async def test_time_prompt_accepts_a_named_clock_without_changing_earlier_facts(chat, venue_service, answer, time):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    url = "https://qtickets.ru/event/test?aff=exact!"
    chat.services.sources.fetch.side_effect = SourcePageError("offline")
    await chat.send_poster(caption=f"Полночь\nКлуб\n21 ноября, в 25:00\n{url}")
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    await chat.reply(11, answer)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto)
    assert f"Время: {time}" in preview.caption and "Дата: 21 ноября" in preview.caption
    assert chat.agent.generate_event_post.call_args.args[0].event.artist == "Полночь"
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [url, url]


@pytest.mark.asyncio
@pytest.mark.parametrize("start,needs_time,clock", [
    (None, False, "19:00"), ("2026-11-21", False, "19:00"), ("2026-11-21T12:00:00Z", False, "20:00"),
    ("2026-11-21T25:00:00Z", True, "20:00"), ("broken-time", True, "20:00"),
])
async def test_widget_invalid_start_requires_a_clock_but_an_absent_clock_can_default(chat, venue_service, start, needs_time, clock):
    payload = {"event": {"id": EVENT_ID, "title": {"text": "Артист"}, "lifetime": {"start": start}},
               "venue": {"name": "Клуб", "address": "Улица, 1"}, "tz": "Asia/Irkutsk"}
    chat.services.parser.parse.return_value.event_url = WIDGET_URL
    chat.services.sources.fetch.return_value = _ticketscloud_event(payload, EVENT_ID, WIDGET_URL)
    chat.services.enrichment = EventEnrichmentService(venue_service)
    await chat.send_poster()
    if needs_time:
        assert "Пришли точное время" in chat.outgoing[-1][1].text
        chat.agent.generate_event_post.assert_not_awaited()
        await chat.reply(11, clock)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto) and f"Время: {clock}" in preview.caption
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [WIDGET_URL, WIDGET_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["Садовая 1", "ул. Садовая, 1"])
async def test_address_label_accepts_a_compact_address_without_altering_following_fields(chat, venue_service, address):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Садовая 1"))
    chat.services.sources.fetch.side_effect = SourcePageError("offline")
    await chat.send_poster(caption=f"Артист\nАдрес:\n{address}\n21 ноября, 20:00\nКлуб\nhttps://qtickets.ru/event/test")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto)
    assert f"Адрес площадки: {address}" in preview.caption and "Время: 20:00" in preview.caption
    assert chat.agent.generate_event_post.call_args.args[0].event.artist == "Артист"


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule,chosen_date", [
    ("21 ноября в 19:00 или 22 ноября", "22 ноября"),
    ("В 19:00 21 ноября или 22 ноября", "22 ноября"),
    ("21 ноября или 22 ноября в 19:00", "21 ноября"),
])
async def test_alternative_date_does_not_inherit_another_dates_time(chat, venue_service, schedule, chosen_date):
    chat.services.parser = EventParser(venue_service)
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="Улица, 1"))
    await chat.send_poster(caption="Артист\nКлуб\n20 ноября в 18:30\nhttps://qtickets.ru/event/test")
    await chat.click(chat.outgoing[-1][0], "source:edit:date")
    await chat.reply(11, schedule)
    assert "Пришли одну точную дату" in chat.outgoing[-1][1].text
    await chat.reply(12, chosen_date)
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    await chat.reply(13, "20:30")
    assert f"Дата: {chosen_date}" in chat.outgoing[-1][1].text
    assert "Время: 20:30" in chat.outgoing[-1][1].text


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_address", ["ул. Новая, 5", "Иркутская обл. Ангарск; ул. Новая, 5", ""])
async def test_labeled_editor_address_has_priority_or_requires_correction(chat, venue_service, explicit_address):
    await chat.database.insert_city_venue("Иркутск", Venue(key="club", name="Клуб", address="ул. Ленина, 7"))
    chat.services.parser = EventParser(venue_service)
    chat.services.venues = venue_service
    chat.services.enrichment = EventEnrichmentService(venue_service)
    chat.services.sources.fetch.return_value[0].venue_name = "Клуб"
    chat.services.sources.fetch.return_value[0].venue_address = "ул. Ленина, 7"
    chat.services.sources.fetch.return_value[0].description = "Описание страницы"
    await chat.send_poster(caption=f"Группа\n21 ноября\nКлуб\nАдрес: {explicit_address}\nhttps://qtickets.ru/event/test")
    card_id, card = chat.outgoing[-1]
    if explicit_address != "ул. Новая, 5":
        assert "Пришли её адрес" in card.text
        chat.agent.generate_event_post.assert_not_awaited()
        await chat.reply(11, "ул. Новая, 5")
        await chat.click(chat.outgoing[-1][0], "venue:once")
        card_id, card = chat.outgoing[-1]
    assert "Артист: Группа\n" in card.text and "Адрес: ул. Новая, 5" in card.text
    await chat.click(card_id, "source:confirm")
    if explicit_address == "ул. Новая, 5":
        await chat.click(chat.outgoing[-1][0], "venue:once")
    assert "Адрес площадки: ул. Новая, 5" in chat.outgoing[-1][1].caption
    assert [venue.address for venue in await venue_service.for_city("Иркутск").list_venues()] == ["ул. Ленина, 7"]


@pytest.mark.asyncio
async def test_saving_equivalent_venue_keeps_editor_address_in_preview(chat, venue_service):
    city_venues = venue_service.for_city("Иркутск")
    chat.services.parser = EventParser(venue_service)
    chat.services.venues = venue_service
    explicit = "г. Иркутск, улица Новая, 5"
    await chat.send_poster(caption=f"Артист\nКлуб\n21 ноября\nАдрес: {explicit}\nhttps://qtickets.ru/event/test")
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    save_id, card = chat.outgoing[-1]
    assert explicit in card.text
    saved = await city_venues.add_custom_venue("Клуб", "ул. Новая, 5")
    await chat.click(save_id, "venue:save")
    assert f"Адрес площадки: {explicit}" in chat.outgoing[-1][1].caption
    assert await city_venues.list_venues() == [saved]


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
