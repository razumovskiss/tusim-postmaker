import pytest
from aiogram.types import MessageEntity

from app.services.entities import utf16_length
from app.services.event_parser import EventParser


@pytest.mark.asyncio
async def test_parses_known_venue_url_date_and_default_time(venue_service):
    parser = EventParser(venue_service)

    parsed = await parser.parse("SALUKI\n21 ноября\nКроп\nhttps://example.com/saluki")

    assert parsed.artist == "SALUKI"
    assert parsed.date == "21 ноября"
    assert parsed.time == "19:00"
    assert parsed.time_explicit is False
    assert parsed.event_url == "https://example.com/saluki"
    assert parsed.venue and parsed.venue.name == "Кроп Арена"
    assert parsed.venue.address == "ул. 14-я Линия, 84"


@pytest.mark.asyncio
@pytest.mark.parametrize("date", ["21.11", "21.11.2026", "2026-11-21"])
async def test_sentence_period_does_not_turn_a_date_into_a_clock(venue_service, date):
    parsed = await EventParser(venue_service).parse(f"SALUKI\n{date}.\nКроп\nhttps://example.com/event")
    assert (parsed.artist, parsed.date, parsed.time, parsed.time_explicit) == ("SALUKI", date, "19:00", False)


@pytest.mark.asyncio
async def test_preserves_explicit_time(venue_service):
    parser = EventParser(venue_service)

    parsed = await parser.parse("SALUKI 21 ноября 20:30 Кроп https://example.com/event")

    assert parsed.time == "20:30"
    assert parsed.time_explicit is True


@pytest.mark.asyncio
async def test_schedule_and_venue_inside_link_are_not_editor_input(venue_service):
    url = "https://www.afisha.ru/concert/krop-test/?priorityDates=12-11-2026"
    parser = EventParser(venue_service)
    parsed = await parser.parse(url)
    assert parsed.event_url == url
    assert (parsed.artist, parsed.venue, parsed.date) == (None, None, None)
    parsed = await parser.parse(url + "\n18 декабря 22:30")
    assert (parsed.date, parsed.time) == ("18 декабря", "22:30")


@pytest.mark.asyncio
async def test_keeps_url_punctuation_on_its_own_line_and_in_telegram_url_entity(venue_service):
    url = "https://www.afisha.ru/concert/test/?priorityDates=12-11-2026!"
    parser = EventParser(venue_service)
    assert (await parser.parse(f"  {url} \n")).event_url == url
    lead = "🎸 "
    entity = MessageEntity(type="url", offset=utf16_length(lead), length=utf16_length(url))
    parsed = await parser.parse(f"{lead}{url} 18 декабря", entities=[entity])
    assert parsed.event_url == url and parsed.date == "18 декабря"


@pytest.mark.asyncio
async def test_reads_a_hidden_ticket_link_after_an_emoji(venue_service):
    url = "https://qtickets.ru/event/test?q=exact!"
    lead = "🎸 "
    entity = MessageEntity(type="text_link", offset=utf16_length(lead), length=utf16_length("Билеты"), url=url)
    parsed = await EventParser(venue_service).parse(f"{lead}Билеты", entities=[entity])
    assert parsed.event_url == url
    assert parsed.artist is None


@pytest.mark.asyncio
async def test_clickable_ticket_call_to_action_is_not_part_of_artist_name(venue_service):
    url = "https://qtickets.ru/event/test"
    facts = "Артист\n12 декабря, Кроп\n"
    label = "Купить билеты на концерт"
    entity = MessageEntity(type="text_link", offset=utf16_length(facts), length=utf16_length(label), url=url)
    parsed = await EventParser(venue_service).parse(facts + label, entities=[entity])
    assert (parsed.artist, parsed.date, parsed.event_url) == ("Артист", "12 декабря", url)
    assert parsed.venue and parsed.venue.key == "krop"


@pytest.mark.asyncio
async def test_keeps_unknown_venue_for_address_dialogue(venue_service):
    parser = EventParser(venue_service)

    parsed = await parser.parse("ARTIST\n10 декабря\nНовый Клуб\nhttps://example.com/event")

    assert parsed.artist == "ARTIST"
    assert parsed.venue is None
    assert parsed.unknown_venue_name == "Новый Клуб"


@pytest.mark.asyncio
@pytest.mark.parametrize("line,address", [("ул. Новая, 5\n", "ул. Новая, 5"), ("", None), ("ул. Новая\n", None)])
async def test_address_continuation_keeps_schedule_and_venue_separate(venue_service, line, address):
    parsed = await EventParser(venue_service).parse(
        f"Группа\nАдрес:\n{line}21 ноября\nКроп\nhttps://qtickets.ru/event/test",
    )
    assert (parsed.artist, parsed.date, parsed.venue.key) == ("Группа", "21 ноября", "krop")
    assert parsed.venue_address == address
    assert parsed.address_needs_confirmation == (address is None)


@pytest.mark.asyncio
@pytest.mark.parametrize("date_line", ["Дата:21 ноября 2026", "21 ноября 2026.", "21 ноября 2026, в 20:00"])
async def test_missing_address_continuation_does_not_swallow_a_date(venue_service, date_line):
    parsed = await EventParser(venue_service).parse(f"Группа\nАдрес:\n{date_line}\nКроп\nhttps://qtickets.ru/event/test")
    assert (parsed.artist, parsed.date, parsed.venue.key) == ("Группа", "21 ноября 2026", "krop")
    assert parsed.address_needs_confirmation and parsed.venue_address is None


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["8 Марта, 1", "8 Марта 1"])
async def test_calendar_named_street_on_labelled_line_keeps_actual_date_and_clock(venue_service, address):
    parsed = await EventParser(venue_service).parse(
        f"Группа\nАдрес:\n{address}\n21 ноября 2026, в 20:00\nКроп\nhttps://qtickets.ru/event/test",
    )
    assert (parsed.artist, parsed.date, parsed.time, parsed.venue_address) == ("Группа", "21 ноября 2026", "20:00", address)
    assert not parsed.address_needs_confirmation
