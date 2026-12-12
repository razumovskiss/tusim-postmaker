import json
from unittest.mock import MagicMock

import pytest

from app.models import PendingEvent
from app.services.event_enrichment import EventEnrichmentService, source_confirmation_text
from app.services.source_events import SourceEventClient, SourcePageError, SourceSessionUnavailable, matches_afisha_session, parse_event_page


AFISHA_URL = "https://www.afisha.ru/concert/test/"
EVENT_ID = "0" * 24
WIDGET_URL = f"https://ticketscloud.com/v1/widgets/common?token=test-widget&event={EVENT_ID}&lang=ru"


def afisha_page(rows, items):
    return (
        '<script type="application/ld+json">' + json.dumps(items) + '</script>'
        + "<script>(window.__nrp = window.__nrp || {})['root'] = "
        + json.dumps({"model": {"Schedule": rows}}) + ";</script>"
    )


def test_afisha_uses_selected_session_and_local_clock():
    selection = "?priorityDates=11-01-2027"
    rows = [{
        "Name": "Тест", "Place": {"Name": "Клуб", "Address": "Улица, 1"},
        "Sessions": [
            {"DateTime": "2027-01-17T00:30:00+08:00", "Url": "/concert/test/" + selection},
            {"DateTime": "2027-01-18T19:00:00+08:00", "Url": "/concert/test/?priorityDates=other"},
        ],
    }]
    html = afisha_page(rows, [
        {"@type": "Organization", "name": "Афиша"},
        {"@type": "MusicEvent", "name": "Тест", "description": "Описание со страницы",
         "startDate": "2027-01-17T00:30:00", "location": {"name": "Клуб"}},
    ])
    event, = parse_event_page(AFISHA_URL + selection, html)
    assert (event.provider, event.artist, event.date, event.time) == ("afisha", "Тест", "17 января", "00:30")
    assert event.session_key == ("/concert/test", "11-01-2027")
    assert (event.venue_name, event.venue_address, event.description) == ("Клуб", "Улица, 1", "Описание со страницы")
    assert len(parse_event_page(AFISHA_URL, html)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "expected_time"), [
    ("2027-01-17 21:45:00+08:00", "21:45"),
    ("2027-01-17T21:45:00+08:00", "21:45"),
    ("2027-01-17", None),
])
@pytest.mark.parametrize("embedded", [True, False])
async def test_afisha_timestamp_formats_reach_confirmation_card(venue_service, start, expected_time, embedded):
    rows = [{
        "Name": "Концерт", "Place": {"Name": "Клуб", "Address": "Улица, 1"},
        "Sessions": [{"DateTime": start, "Url": "/concert/test/"}],
    }] if embedded else []
    items = [{
        "@type": "MusicEvent", "name": "Концерт",
        "startDate": "2027-01-17T21:45:00+08:00" if embedded else start,
        "performer": {"name": "Артист из JSON-LD"}, "location": {"name": "Клуб"},
    }]
    event, = parse_event_page(AFISHA_URL, afisha_page(rows, items))
    assert event.date == "17 января" and event.time == expected_time
    if expected_time or not embedded:
        assert event.artist == "Артист из JSON-LD"
    pending = PendingEvent(
        telegram_user_id=1, telegram_message_id=2, photo_file_id="file", local_image_path="poster.jpg",
        artist="Артист", venue_name="Клуб", venue_address="Улица, 1", user_fields=["venue"],
    )
    confirmed = await EventEnrichmentService(venue_service).apply(pending, event)
    time_row = f"Время: {expected_time or '19:00 (по умолчанию)'}"
    assert time_row in source_confirmation_text(confirmed).splitlines()


@pytest.mark.parametrize("selector", ["stale", ""])
@pytest.mark.parametrize("has_schedule", [False, True])
def test_afisha_does_not_select_a_different_session_even_after_redirect(selector, has_schedule):
    start = "2027-01-17T00:30:00"
    items = [{"@type": "MusicEvent", "name": "Другое", "startDate": start, "location": {"name": "Клуб"}}]
    rows = [{
        "Name": "Другое", "Place": {"Name": "Клуб", "Address": "Улица, 1"},
        "Sessions": [{"DateTime": start, "Url": "/concert/test/?priorityDates=available"}],
    }] if has_schedule else []
    with pytest.raises(SourceSessionUnavailable) as error:
        parse_event_page(AFISHA_URL, afisha_page(rows, items), requested_url=AFISHA_URL + "?priorityDates=" + selector)
    assert [event.date for event in error.value.alternatives] == (["17 января"] if has_schedule else [])


@pytest.mark.parametrize("ambiguous", [False, True])
def test_afisha_links_same_named_events_by_local_slot_and_venue(ambiguous):
    start = "2027-01-17T00:30:00"
    rows = [{
        "Name": "Тест", "Place": {"Name": "Вторая площадка", "Address": "Город, Улица, 2"},
        "Sessions": [{"DateTime": start, "Url": "/concert/test/"}],
    }]
    items = [
        {"@type": "MusicEvent", "name": "Тест", "startDate": day, "location": {
            "name": place, "address": {"streetAddress": address},
        }, "performer": {"name": artist}, "description": f"Описание: {artist}", "typicalAgeRange": age}
        for day, place, address, artist, age in [
            ("2027-01-16T00:30:00", "Первая площадка", "Улица, 1", "Первый", "18+"),
            ("2026-01-17T00:30:00", "Вторая площадка", "Улица, 2", "Прошлогодний", "18+"),
            (start, "Первая площадка", "Улица, 1", "Соседний", "18+"),
            (start, "Вторая площадка", "Улица, 2", "Второй", "12+"),
        ]
    ]
    if ambiguous:
        items.append({**items[-1], "performer": {"name": "Третий"}})
    event, = parse_event_page(AFISHA_URL, afisha_page(rows, items))
    fields = (event.artist, event.description, event.age_restriction)
    assert fields == ((None, None, None) if ambiguous else ("Второй", "Описание: Второй", "12+"))
    assert event.venue_address == ("Город, Улица, 2" if ambiguous else "Улица, 2")


def test_afisha_structured_event_without_schedule_and_blocked_page():
    html = """<script type="application/ld+json">{"@type":"MusicEvent","name":"Тест",
        "startDate":"2027-01-17T00:30:00+08:00","location":{"address":{"addressLocality":"Город"}}}</script>"""
    event, = parse_event_page(AFISHA_URL, html)
    assert (event.artist, event.date, event.time, event.venue_address) == ("Тест", "17 января", "00:30", None)
    assert parse_event_page(AFISHA_URL, '<meta property="og:title" content="Один момент…">') == []


def afisha_session_page(start, *, items=(), host="", zone=None):
    return afisha_page([{
        "Name": "Тест", "Place": {"Name": "Клуб", "Address": "улица Ленина, 1", "timeZone": zone},
        "Sessions": [{"DateTime": start, "Url": host + "/concert/test/?priorityDates=session"}],
    }], items)


@pytest.mark.parametrize("duplicate_status, expected", [
    ("EventCancelled", "eventcancelled"), ("EventScheduled", "conflicting"),
])
def test_afisha_keeps_status_even_when_optional_details_are_ambiguous(duplicate_status, expected):
    start = "2026-11-21T19:00:00+08:00"
    item = {"@type": "MusicEvent", "name": "Тест", "startDate": start, "location": {"name": "Клуб"},
            "eventStatus": "EventCancelled"}
    html = afisha_session_page(start, items=[item, {**item, "eventStatus": duplicate_status}])
    event, = parse_event_page(AFISHA_URL, html)
    assert event.event_status == expected and event.artist is None


@pytest.mark.parametrize("day,expected", [(1, "conflicting"), (2, "eventscheduled")])
def test_afisha_status_checks_instant_even_if_cancellation_has_no_local_zone(day, expected):
    start = "2026-12-01T19:00:00+08:00"
    base = {"@type": "MusicEvent", "name": "Тест", "location": {"name": "Клуб"}}
    items = [
        {**base, "startDate": start, "eventStatus": "EventScheduled"},
        {**base, "startDate": f"2026-12-0{day}T11:00:00Z", "eventStatus": "EventCancelled"},
    ]
    event, = parse_event_page(AFISHA_URL + "?priorityDates=session", afisha_session_page(start, items=items))
    assert event.event_status == expected


@pytest.mark.parametrize("title,venue,expected", [
    ("ТЕСТ", "КЛУБ", "conflicting"), ("ДРУГОЙ", "КЛУБ", "eventscheduled"),
    ("ТЕСТ", "ДРУГАЯ ПЛОЩАДКА", "eventscheduled"),
])
def test_afisha_status_uses_normalized_names_without_merging_different_events(title, venue, expected):
    start = "2026-12-01T19:00:00+08:00"
    record = {"@type": "MusicEvent", "startDate": start}
    items = [
        {**record, "name": "Тест", "location": {"name": "Клуб"}, "eventStatus": "EventScheduled"},
        {**record, "name": title, "location": {"name": venue}, "eventStatus": "EventCancelled"},
    ]
    event, = parse_event_page(AFISHA_URL + "?priorityDates=session", afisha_session_page(start, items=items))
    assert (event.title, event.venue_name, event.event_status) == ("Тест", "Клуб", expected)


def test_afisha_selector_must_match_schedule_and_allowed_host():
    url = AFISHA_URL + "?priorityDates=session"
    original = afisha_session_page("2026-11-21T19:00:00+08:00")
    expected, = parse_event_page(url, original)
    assert matches_afisha_session(url, [expected], expected)
    for changed in ("2026-11-22T19:00:00+08:00", "2027-11-21T19:00:00+08:00", "2026-11-21T21:00:00+08:00"):
        assert not matches_afisha_session(url, parse_event_page(url, afisha_session_page(changed)), expected)
    with pytest.raises(SourceSessionUnavailable):
        parse_event_page(url, afisha_session_page("2026-11-21T19:00:00+08:00", host="https://example.org"))


@pytest.mark.parametrize(("start", "zone", "date", "time"), [
    ("2026-11-21T17:30:00Z", "Asia/Irkutsk", "22 ноября", "01:30"),
    ("2026-11-21T19:30:00+03:00", "Asia/Irkutsk", "22 ноября", "00:30"),
    ("2026-11-21T17:30:00Z", None, None, None),
    ("2026-11-21t19:30:00+08:00", None, "21 ноября", "19:30"),
])
@pytest.mark.parametrize("embedded", [True, False])
def test_afisha_uses_local_schedule_or_asks_when_zone_is_unknown(start, zone, date, time, embedded):
    item = {"@type": "MusicEvent", "name": "Тест", "startDate": start, "location": {"name": "Клуб", "timeZone": zone}}
    html = afisha_session_page(start, zone=zone) if embedded else afisha_page([], [item])
    event, = parse_event_page(AFISHA_URL, html)
    assert (event.date, event.time, event.time_needs_confirmation) == (date, time, time is None)


@pytest.fixture
def widget(monkeypatch):
    payload = {
        "event": {"id": EVENT_ID, "title": {"text": "Тест", "desc": "<p>Описание.</p>"},
                  "lifetime": {"start": "2027-01-16 21:30:00"}, "age_rating": 16},
        "venue": {"name": "Клуб", "address": "Улица, 1"},
        "tz": "Asia/Irkutsk",
    }
    async def chunks(size):
        yield json.dumps(payload).encode()

    session = MagicMock()
    session.__aenter__.return_value = session
    response = session.post.return_value.__aenter__.return_value
    response.status = 200
    response.content_type = "application/json"
    response.content.iter_chunked = chunks
    monkeypatch.setattr("app.services.source_events.aiohttp.ClientSession", lambda **opts: session)
    return payload, session


@pytest.mark.asyncio
async def test_widget_fetches_only_linked_event_and_uses_venue_timezone(widget):
    _, session = widget
    event, = await SourceEventClient().fetch(WIDGET_URL)
    args, kwargs = session.post.call_args
    assert args == ("https://ticketscloud.com/v1/services/widget",)
    assert kwargs["json"] == {"event": EVENT_ID}
    assert kwargs["headers"]["Authorization"] == "token test-widget" and kwargs["allow_redirects"] is False
    assert (event.provider, event.source_url, event.artist, event.date, event.time) == (
        "ticketscloud", WIDGET_URL, "Тест", "17 января", "05:30",
    )
    assert (event.venue_name, event.venue_address, event.description, event.age_restriction) == (
        "Клуб", "Улица, 1", "Описание.", "16+",
    )


@pytest.mark.asyncio
async def test_widget_asks_for_published_time_without_timezone(widget, venue_service):
    payload, _ = widget
    del payload["tz"]
    event, = await SourceEventClient().fetch(WIDGET_URL)
    pending = PendingEvent(
        telegram_user_id=1, telegram_message_id=2, photo_file_id="file", local_image_path="poster.jpg",
        artist="Артист", venue_name="Клуб", venue_address="Улица, 1", date="17 января", user_fields=["venue", "date"],
    )
    enriched = await EventEnrichmentService(venue_service).apply(pending, event)
    assert enriched.source_time_needs_confirmation and "time" not in enriched.source_fields


@pytest.mark.asyncio
async def test_widget_keeps_date_only_without_timezone_conversion(widget):
    payload, _ = widget
    payload["event"]["lifetime"]["start"] = "2026-12-12"
    del payload["tz"]
    event, = await SourceEventClient().fetch(WIDGET_URL)
    assert (event.date, event.date_year, event.time, event.time_needs_confirmation) == ("12 декабря", 2026, None, False)


@pytest.mark.asyncio
async def test_widget_unknown_zone_and_mismatched_event(widget):
    payload, _ = widget
    payload["tz"] = "Wrong/Zone"
    event, = await SourceEventClient().fetch(WIDGET_URL)
    assert event.date is None and event.time is None
    payload["event"]["id"] = "another"
    with pytest.raises(SourcePageError):
        await SourceEventClient().fetch(WIDGET_URL)


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    WIDGET_URL.replace("ticketscloud.com", "ticketscloud.com.example"),
    WIDGET_URL.replace("/v1/widgets/common", "/somewhere"),
    WIDGET_URL.replace("https:", "http:"),
    WIDGET_URL.replace("test-widget", ""),
    WIDGET_URL + "&event=another",
])
async def test_invalid_widget_never_issues_request(url, widget):
    with pytest.raises(SourcePageError):
        await SourceEventClient().fetch(url)
    widget[1].post.assert_not_called()
