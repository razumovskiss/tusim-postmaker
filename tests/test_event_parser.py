import pytest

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
async def test_preserves_explicit_time(venue_service):
    parser = EventParser(venue_service)

    parsed = await parser.parse("SALUKI 21 ноября 20:30 Кроп https://example.com/event")

    assert parsed.time == "20:30"
    assert parsed.time_explicit is True


@pytest.mark.asyncio
async def test_keeps_unknown_venue_for_address_dialogue(venue_service):
    parser = EventParser(venue_service)

    parsed = await parser.parse("ARTIST\n10 декабря\nНовый Клуб\nhttps://example.com/event")

    assert parsed.artist == "ARTIST"
    assert parsed.venue is None
    assert parsed.unknown_venue_name == "Новый Клуб"
