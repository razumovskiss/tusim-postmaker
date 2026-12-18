import asyncio
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, DeleteMessages, SendMessage

from app.bot.states import EventStates
from app.models import DEFAULT_CITY, Venue
from app.services.event_parser import EventParser
from app.services.source_events import SourceEvent, SourceFetchError
from app.services.venue_service import VenueService
from test_draft_handlers import chat
from test_plain_input import poster_state


pytestmark = pytest.mark.asyncio


def previous(chat):
    mid, prompt = chat.outgoing[-1]
    buttons = [b for row in prompt.reply_markup.inline_keyboard for b in row]
    back, = [b for b in buttons if "Прошлый этап" in b.text]
    assert back.callback_data == "source:back"
    assert sum(b.callback_data == "source:cancel" for b in buttons) == 1
    return chat.click(mid, back.callback_data)


@pytest.mark.parametrize(("short", "full"), [
    ("кск", "КСК «Экспресс»"), ("КсК экспресс", "КСК «Экспресс»"),
    ("КСК \"Экспресс\"", "КСК «Экспресс»"), ("КРОП", "Кроп Арена"),
    ("КСК   Экспресс", "КСК «Экспресс»"), ("Кроп-Арена", "Кроп Арена"),
])
async def test_alias_in_caption_and_venue_correction(chat, database, venue_service, short, full):
    await database.set_editor(42, DEFAULT_CITY)
    chat.services.venues = venue_service
    chat.services.parser = EventParser(venue_service)
    await chat.send_poster(caption=f"Группа\n21 ноября\n{short}\nhttps://example.com/event")
    card, prompt = chat.outgoing[-1]
    assert f"Место: {full}\n" in prompt.text and "Артист: Группа\n" in prompt.text
    await chat.click(card, "source:edit:venue")
    await chat.send(2001, text=short)
    assert f"Место: {full}\n" in chat.outgoing[-1][1].text


async def test_existing_ksk_gets_aliases_once_without_leaking_to_another_city(database):
    await database.add_venue(Venue(key="custom", name="КСК «Экспресс»", address="ул. Закруткина, 67а",
                                   aliases=["Старый вариант"]))
    directory = VenueService(database, Path(__file__).resolve().parents[1] / "config" / "venues.json")
    await directory.initialize()
    await directory.initialize()
    venue = await directory.find("кск")
    assert venue and venue.key == "custom" and venue.address == "ул. Закруткина, 67а"
    assert await directory.find("Старый вариант") == venue
    assert [v for v in await directory.list_venues() if v.name == venue.name] == [venue]
    assert await directory.for_city("Иркутск").find("кск") is None
    assert await directory.find_in_text("КСКА Кропоткин") is None


async def test_alias_does_not_override_longer_name_or_explicit_address(venue_service):
    parser = EventParser(venue_service)
    parsed = await parser.parse("Группа\n21 ноября\nКСК «Олимп»")
    assert not parsed.venue and parsed.unknown_venue_name == "КСК «Олимп»"
    parsed = await parser.parse("Группа кск 21 ноября 20:30\nАдрес: ул. Новая, 7")
    assert parsed.venue.name == "КСК «Экспресс»" and parsed.artist == "Группа"
    assert parsed.venue_address == "ул. Новая, 7"


async def test_walk_back_without_answering_then_change_and_cancel(chat, venue_service):
    chat.services.venues = venue_service
    chat.services.parser = EventParser(venue_service)
    await chat.send_poster()
    state = poster_state(chat)
    await previous(chat)
    await chat.click(chat.outgoing[-1][0], "source:keep_poster")
    assert await state.get_state() == EventStates.waiting_url.state
    await chat.send(2000, text="https://example.com/event")
    await chat.send(2001, text="Артист")
    await chat.send(2002, text="21 ноября 20:00")
    await chat.send(2003, text="Новое место")
    await chat.send(2004, text="Ленина, 1")
    assert await state.get_state() == EventStates.waiting_venue_save.state
    await previous(chat)
    assert await state.get_state() == EventStates.waiting_venue_address.state
    assert not (await state.get_data())["pending"]["venue_address"]
    await chat.send(2005, text="???")
    await previous(chat)
    assert await state.get_state() == EventStates.waiting_venue_name.state
    assert not (await state.get_data())["pending"]["unknown_venue_name"]
    await previous(chat)
    assert await state.get_state() == EventStates.waiting_date.state
    data = (await state.get_data())["pending"]
    assert data["artist"] == "Артист" and data["date"] is None and data["time"] == "19:00"
    await chat.send(2006, text="23 ноября")
    await previous(chat)
    await previous(chat)
    assert await state.get_state() == EventStates.waiting_artist.state
    await previous(chat)
    assert await state.get_state() == EventStates.waiting_url.state
    data = await state.get_data()
    assert not data["pending"]["event_url"] and not data.get("accepted_source")
    assert await venue_service.for_city("Иркутск").find("Новое место") is None
    await chat.click(chat.outgoing[-1][0], "source:cancel")
    assert not await state.get_data()
    removed = {i for call in chat.requests if isinstance(call, DeleteMessages) for i in call.message_ids}
    assert set(range(2000, 2007)) <= removed
    chat.agent.generate_event_post.assert_not_awaited()


@pytest.mark.parametrize("field", ["artist", "date", "venue", "address", "promo", "reschedule"])
async def test_back_from_edit_restores_only_that_card_even_on_double_click(chat, field):
    await chat.send_poster(8)
    other = await poster_state(chat, 8).get_data()
    await chat.send_poster()
    card_id, card = chat.outgoing[-1]
    await chat.click(card_id, "source:edit:" + field)
    await asyncio.gather(previous(chat), previous(chat))
    restored_id, restored = chat.outgoing[-1]
    assert restored.text == card.text and restored.reply_markup == card.reply_markup
    assert await poster_state(chat, 8).get_data() == other
    assert await poster_state(chat).get_state() == EventStates.waiting_source_confirmation.state
    await chat.click(card_id, "source:confirm")
    assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    assert chat.outgoing[-1][0] == restored_id
    chat.agent.generate_event_post.assert_not_awaited()


async def test_back_uses_original_session_choices_and_requires_fresh_link(chat):
    parsed = chat.services.parser.parse.return_value
    chat.services.sources.fetch.return_value = [
        SourceEvent(provider="qtickets", source_url=parsed.event_url, time=t) for t in ("17:00", "20:00")
    ]
    chat.services.enrichment.apply.side_effect = lambda event, source: event.model_copy(update={"time": source.time})
    await chat.send_poster()
    choice, prompt = chat.outgoing[-1]
    await chat.click(choice, "source:pick:0")
    await previous(chat)
    assert chat.outgoing[-1][1].reply_markup == prompt.reply_markup
    await chat.click(chat.outgoing[-1][0], "source:pick:1")
    assert "20:00" in chat.outgoing[-1][1].text
    await previous(chat)
    await previous(chat)
    state = poster_state(chat)
    assert await state.get_state() == EventStates.waiting_url.state
    data = await state.get_data()
    assert not data["pending"]["event_url"] and not data.get("source_candidates")
    assert data["pending"]["artist"] == parsed.artist
    chat.services.sources.fetch.assert_awaited_once()
    url = "https://example.com/other?ref=123"
    chat.services.sources.fetch.return_value = [SourceEvent(provider="qtickets", source_url=url, time="19:30")]
    await chat.send(2001, text=url)
    await chat.click(chat.outgoing[-1][0], "source:confirm")
    preview = chat.outgoing[-1][1]
    assert "19:30" in preview.caption and "20:00" not in preview.caption
    assert [entity.url for entity in preview.caption_entities if entity.url] == [url, url]


async def test_back_after_accepting_suggested_url_restores_the_choice(chat):
    parsed = chat.services.parser.parse.return_value
    parsed.suggested_url, parsed.event_url = parsed.event_url, None
    await chat.send_poster()
    mid, question = chat.outgoing[-1]
    await chat.click(mid, "source:accept_url")
    await previous(chat)
    assert chat.outgoing[-1][1].reply_markup == question.reply_markup
    assert chat.outgoing[-1][1].text == question.text
    await previous(chat)
    assert not (await poster_state(chat).get_data()).get("suggested_url")
    chat.services.sources.fetch.assert_awaited_once()


async def test_back_from_city_warning_reopens_the_session_list(chat):
    url = chat.services.parser.parse.return_value.event_url
    chat.services.sources.fetch.return_value = [
        SourceEvent(provider="qtickets", source_url=url, venue_city=city, venue_name=hall)
        for city, hall in [("Москва", "Первый"), ("Иркутск", "Второй")]
    ]
    await chat.send_poster()
    mid, choice = chat.outgoing[-1]
    await chat.click(mid, "source:pick:0")
    assert "Москва" in chat.outgoing[-1][1].text
    await previous(chat)
    assert chat.outgoing[-1][1].reply_markup == choice.reply_markup
    await chat.click(chat.outgoing[-1][0], "source:pick:1")
    assert await poster_state(chat).get_state() == EventStates.waiting_source_confirmation.state
    chat.services.sources.fetch.assert_awaited_once()


async def test_return_from_time_after_reschedule_then_restore_original_card(chat):
    chat.services.enrichment.apply.side_effect = lambda event, source: event.model_copy(update={
        "source_enriched": True, "source_fields": ["date", "time"], "time": "20:00",
    })
    await chat.send_poster()
    card, original = chat.outgoing[-1]
    await chat.click(card, "source:edit:reschedule")
    await chat.send(2001, text="на 23 ноября")
    assert await poster_state(chat).get_state() == EventStates.waiting_time.state
    await previous(chat)
    assert await poster_state(chat).get_state() == EventStates.waiting_reschedule.state
    await previous(chat)
    assert chat.outgoing[-1][1].text == original.text
    chat.agent.generate_event_post.assert_not_awaited()


async def test_failed_previous_delivery_does_not_consume_history(chat):
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:edit:venue")
    state = poster_state(chat)
    before = await state.get_data()

    async def fail(method):
        if isinstance(method, SendMessage):
            raise TelegramNetworkError(method, "offline")

    chat.before_request.side_effect = fail
    await previous(chat)
    assert await state.get_data() == before
    assert await state.get_state() == EventStates.waiting_venue_name.state
    chat.before_request.side_effect = None
    await previous(chat)
    assert await state.get_state() == EventStates.waiting_source_confirmation.state


async def test_going_back_from_cancelled_session_cannot_enable_manual_fallback(chat):
    parsed = chat.services.parser.parse.return_value
    parsed.artist = None
    parsed.event_url = "https://qtickets.ru/event/test"
    chat.services.sources.fetch.side_effect = [
        SourceFetchError("timeout"),
        [SourceEvent(provider="qtickets", source_url=parsed.event_url, event_status="eventcancelled")],
        SourceFetchError("timeout"),
    ]
    await chat.send_poster()
    await chat.click(chat.outgoing[-1][0], "source:retry_url")
    await previous(chat)
    assert await poster_state(chat).get_state() == EventStates.waiting_url.state
    await chat.send(2001, text=parsed.event_url)
    assert await poster_state(chat).get_state() == EventStates.waiting_url.state
    chat.agent.generate_event_post.assert_not_awaited()
