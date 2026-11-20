import json
from unittest.mock import MagicMock

import pytest

from app.services.source_events import SourceEventClient, SourcePageError, parse_event_page


AFISHA_URL = "https://www.afisha.ru/concert/test/"
EVENT_ID = "0" * 24
WIDGET_URL = f"https://ticketscloud.com/v1/widgets/common?token=test-widget&event={EVENT_ID}&lang=ru"


def test_afisha_uses_selected_session_and_local_clock():
    selection = "?priorityDates=11-01-2027"
    rows = [{
        "Name": "Тест", "Place": {"Name": "Клуб", "Address": "Улица, 1"},
        "Sessions": [
            {"DateTime": "2027-01-17T00:30:00+08:00", "Url": "/concert/test/" + selection},
            {"DateTime": "2027-01-18T19:00:00+08:00", "Url": "/concert/test/?priorityDates=other"},
        ],
    }]
    html = """<script type="application/ld+json">{"@graph":[
        {"@type":"Organization","name":"Афиша"},
        {"@type":"MusicEvent","name":"Тест","description":"Описание со страницы"}
    ]}</script>"""
    html += "<script>(window.__nrp = window.__nrp || {})['root'] = "
    html += json.dumps({"model": {"Schedule": rows}}) + ";</script>"
    event, = parse_event_page(AFISHA_URL + selection, html)
    assert (event.provider, event.artist, event.date, event.time) == ("afisha", "Тест", "17 января", "00:30")
    assert (event.venue_name, event.venue_address, event.description) == ("Клуб", "Улица, 1", "Описание со страницы")
    assert len(parse_event_page(AFISHA_URL, html)) == 2


def test_afisha_structured_event_without_schedule_and_blocked_page():
    html = """<script type="application/ld+json">{"@type":"MusicEvent","name":"Тест",
        "startDate":"2027-01-17T00:30:00+08:00","location":{"address":{"addressLocality":"Город"}}}</script>"""
    event, = parse_event_page(AFISHA_URL, html)
    assert (event.artist, event.date, event.time, event.venue_address) == ("Тест", "17 января", "00:30", None)
    assert parse_event_page(AFISHA_URL, '<meta property="og:title" content="Один момент…">') == []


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
