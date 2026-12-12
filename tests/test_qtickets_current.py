import asyncio
import json
import socket
import ssl
import urllib.error
from http.client import IncompleteRead
from unittest.mock import MagicMock

import pytest

from app.services.source_events import (
    MAX_PAGE_BYTES, SourceEventClient, SourceFetchError, SourcePageError, UnsupportedSourceError,
    is_event_source_url, is_qtickets_url, parse_event_page,
)


SHORT_URL = "https://qtickets.ru/event/123?base_color=ABC123&ref=exact!"
CATALOG_URL = "https://example.qtickets.events/123-concert"


@pytest.mark.parametrize("url,expected", [
    (SHORT_URL, True), (CATALOG_URL, True), ("https://www.qtickets.ru/", True),
    ("https://qtickets.events/about", True), ("https://afisha.yandex.ru/event/123", False),
    ("https://qtickets.ru.example/event/123", False), ("https://evilqtickets.events/", False),
    ("https://example@qtickets.ru/", False), ("https://qtickets.ru:8080/", False),
    ("http://example.qtickets.events/", False),
])
def test_qtickets_provider_detection_uses_the_same_https_allowlist_as_fetch(url, expected):
    assert is_qtickets_url(url) is expected


def _page(title, *records):
    scripts = "".join(f'<script type="application/ld+json">{json.dumps(record)}</script>' for record in records)
    return f'<meta property="og:title" content="{title}">{scripts}'


@pytest.mark.parametrize("url,heading,expected_date", [
    (SHORT_URL, "Билеты на вечеринку Группа, Зал (Ростов-на-Дону)", None),
    (CATALOG_URL, "Билеты на концерт Группа, Зал (Ростов-на-Дону) – Qtickets Афиша", None),
    (CATALOG_URL, "Билеты на концерт Группа, 21 ноября 2026, Зал (Ростов-на-Дону) – Qtickets Афиша", "21 ноября"),
])
def test_qtickets_provider_heading_recovers_facts_independently_of_the_date(url, heading, expected_date):
    assert is_event_source_url(url)
    event, = parse_event_page(url, _page(heading))
    assert (event.artist, event.venue_name, event.venue_city) == ("Группа", "Зал", "Ростов-на-Дону")
    assert (event.date, event.time, event.venue_address) == (expected_date, None, None)
    assert event.source_url == url


@pytest.mark.parametrize("title", [
    "Билеты на концерт Группа, Зал (Вход с 18:00)",
    "Билеты на концерт Группа, Зал (16+)",
    "Билеты на концерт Группа, Зал, Сцена (Москва)",
    "Программа, новости (Москва)",
])
def test_qtickets_undated_heading_does_not_guess_at_ambiguous_parts(title):
    event, = parse_event_page(SHORT_URL, _page(title))
    assert not any((event.artist, event.venue_name, event.venue_city, event.date, event.time))


def test_catalog_preserves_scene_name_next_to_the_city():
    heading = "Билеты на концерт Группа, 21 ноября, Зал (Сцена 2) (Москва) – Qtickets Афиша"
    event, = parse_event_page(CATALOG_URL, _page(heading))
    assert (event.venue_name, event.venue_city) == ("Зал (Сцена 2)", "Москва")


def test_catalog_title_without_structured_data_keeps_short_artist_name():
    heading = "Билеты на концерт Группа | Сольный концерт в Иркутске, 21 ноября, Зал (Иркутск) – Qtickets Афиша"
    event, = parse_event_page(CATALOG_URL, _page(heading))
    assert (event.artist, event.venue_city) == ("Группа", "Иркутск")


@pytest.mark.parametrize("performer,subtitle,expected", [
    (None, "Большой сольный концерт в Ростове-на-Дону", "Группа"),
    (None, "Сольный концерт в Иркутске", "Группа | Сольный концерт в Иркутске"),
    (None, "Гости и друзья", "Группа | Гости и друзья"),
    ({"name": "Дуэт"}, "Большой сольный концерт в Ростове-на-Дону", "Дуэт"),
])
def test_qtickets_only_strips_matching_city_concert_subtitle_from_artist_fallback(performer, subtitle, expected):
    name = f"Группа | {subtitle}"
    record = {
        "@type": "Event", "name": name, "performer": performer, "startDate": "2027-01-21T17:00:00+03:00",
        "location": {"name": "Зал", "address": {"addressLocality": "Ростов-на-Дону"}},
    }
    heading = f"Билеты на концерт {name}, 21 января 2027, Зал (Ростов-на-Дону) – Qtickets Афиша"
    event, = parse_event_page(CATALOG_URL, _page(heading, record))
    assert (event.title, event.artist, event.time) == (name, expected, "17:00")


@pytest.mark.parametrize("note", [
    "Большой зал", "Малая сцена", "Перенос", "Билеты проданы", "Открытие дверей", "Балкон", "Отмена",
])
def test_parenthetical_note_does_not_establish_a_city(note):
    heading = f"Билеты на концерт Группа, 21 ноября, Клуб ({note})"
    event, = parse_event_page(SHORT_URL, _page(heading))
    assert (event.artist, event.date, event.venue_name) == ("Группа", "21 ноября", "Клуб")
    assert not event.venue_city


@pytest.mark.parametrize("city", ["Москва", "Ростов-на-Дону", "Нижний Новгород", "Санкт-Петербург"])
def test_city_in_the_qtickets_heading_is_not_derived_from_the_domain(city):
    heading = f"Билеты на концерт Группа, 21 ноября, Зал ({city}) – Qtickets Афиша"
    event, = parse_event_page(CATALOG_URL, _page(heading))
    assert (event.venue_name, event.venue_city) == ("Зал", city)


def test_catalog_city_for_another_clock_cannot_supply_a_missing_locality():
    heading = "Билеты на концерт Группа, 21 ноября 2026 в 21:00, Зал (Москва) – Qtickets Афиша"
    record = {
        "@type": "MusicEvent", "name": "Группа", "startDate": "2026-11-21T20:30:00+03:00",
        "location": {"name": "Зал"},
    }
    event, = parse_event_page(CATALOG_URL, _page(heading, record))
    assert (event.time, event.venue_city) == ("20:30", None)


def test_catalog_city_confirms_matching_address_but_does_not_override_another_session():
    record = {
        "@type": "MusicEvent", "name": "Группа", "startDate": "2026-11-21T20:30:00+03:00",
        "location": {"name": "Зал", "address": "Ленина 10, Ростов-на-Дону, Россия"},
    }
    heading = "Билеты на концерт Группа, Зал (Ростов-на-Дону) – Qtickets Афиша"
    event, = parse_event_page(CATALOG_URL, _page(heading, record))
    assert (event.venue_city, event.venue_city_candidate) == ("Ростов-на-Дону", None)
    assert (event.date, event.time, event.venue_address) == ("21 ноября", "20:30", record["location"]["address"])

    other = dict(record, startDate="2026-12-03T19:00:00+03:00", location={"name": "Зал"})
    events = parse_event_page(CATALOG_URL, _page(heading, record, other))
    assert len(events) == 2
    assert not events[1].venue_city and not events[1].venue_address
    assert (events[1].date, events[1].time) == ("3 декабря", "19:00")


@pytest.mark.parametrize("original_status,expected_status", [
    (None, "eventcancelled"), ("EventScheduled", "conflicting"),
])
def test_catalog_status_and_conflicting_city_cannot_be_overwritten_by_the_title(original_status, expected_status):
    record = {
        "@type": "MusicEvent", "name": "Группа", "startDate": "2026-11-21",
        "location": {"name": "Зал", "address": {"addressLocality": "Москва"}}, "eventStatus": original_status,
    }
    heading = "Билеты на концерт Группа, 21 ноября 2026 в 21:00, Зал (Иркутск) – Qtickets Афиша"
    event, = parse_event_page(CATALOG_URL, _page(heading, record, dict(record, eventStatus="EventCancelled")))
    assert event.event_status == expected_status
    assert event.venue_city == "Москва"
    assert not event.time and event.time_needs_confirmation


@pytest.fixture
def opener(monkeypatch):
    opener = MagicMock()
    monkeypatch.setattr("app.services.source_events.urllib.request.build_opener", lambda *_: opener)
    return opener


def _response(url):
    response = MagicMock()
    response.__enter__.return_value = response
    response.geturl.return_value = url
    response.headers.get_content_type.return_value = "text/html"
    response.headers.get_content_charset.return_value = "utf-8"
    response.length = 0
    response.read.return_value = _page("Билеты на концерт Группа, 21 ноября, Зал (Москва)").encode()
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("url,error", [
    (SHORT_URL, urllib.error.URLError(TimeoutError("TLS handshake timed out"))),
    (CATALOG_URL, ConnectionResetError()),
])
async def test_qtickets_retries_a_transient_connection_error_once_on_the_same_url(opener, url, error):
    opener.open.side_effect = [error, _response(url)]
    event, = await SourceEventClient().fetch(url)
    assert event.source_url == url and event.artist == "Группа"
    assert [call.args[0].full_url for call in opener.open.call_args_list] == [url, url]
    assert 0 < opener.open.call_args_list[0].kwargs["timeout"] < 12
    assert 0 < opener.open.call_args_list[1].kwargs["timeout"] <= 12


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError(), ConnectionResetError(), ConnectionAbortedError()])
async def test_qtickets_restarts_the_same_get_on_interrupted_read(opener, error, monkeypatch):
    times = iter((0.0, 5.0))
    monkeypatch.setattr("app.services.source_events.monotonic", lambda: next(times))
    first = _response(CATALOG_URL)
    first.read.side_effect = error
    second = _response(SHORT_URL)
    opener.open.side_effect = [first, second]
    event, = await SourceEventClient().fetch(SHORT_URL)
    assert (event.source_url, event.artist) == (SHORT_URL, "Группа")
    first.__exit__.assert_called_once()
    for response in (first, second):
        response.read.assert_called_once_with(MAX_PAGE_BYTES + 1)
    assert [call.args[0].full_url for call in opener.open.call_args_list] == [SHORT_URL, SHORT_URL]
    assert [call.kwargs["timeout"] for call in opener.open.call_args_list] == [6.0, 7.0]


@pytest.mark.asyncio
async def test_qtickets_has_one_retry_for_open_and_read_combined(opener):
    response = _response(CATALOG_URL)
    response.read.side_effect = TimeoutError("private diagnostic")
    opener.open.side_effect = [ConnectionResetError(), response]
    with pytest.raises(SourceFetchError) as caught:
        await SourceEventClient().fetch(CATALOG_URL)
    assert opener.open.call_count == 2
    assert caught.value.reason == "timeout"
    assert "private diagnostic" not in str(caught.value)


@pytest.mark.asyncio
async def test_qtickets_no_third_attempt(opener):
    opener.open.side_effect = TimeoutError()
    with pytest.raises(SourcePageError):
        await SourceEventClient().fetch(SHORT_URL)
    assert opener.open.call_count == 2


@pytest.mark.asyncio
async def test_qtickets_does_not_retry_after_exhausting_connection_budget(opener, monkeypatch):
    times = iter((0.0, 12.0))
    monkeypatch.setattr("app.services.source_events.monotonic", lambda: next(times))
    opener.open.side_effect = TimeoutError()
    with pytest.raises(SourcePageError):
        await SourceEventClient().fetch(SHORT_URL)
    assert opener.open.call_count == 1


@pytest.mark.asyncio
async def test_qtickets_limits_total_wait_even_when_the_socket_keeps_receiving_data(monkeypatch):
    async def stalled_request(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr("app.services.source_events.asyncio.to_thread", stalled_request)
    with pytest.raises(SourceFetchError) as caught:
        await asyncio.wait_for(SourceEventClient(timeout_seconds=0.01).fetch(CATALOG_URL), timeout=1)
    assert caught.value.reason == "timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("url,error", [
    (SHORT_URL, urllib.error.HTTPError(SHORT_URL, 403, "Denied", {}, None)),
    (SHORT_URL, UnsupportedSourceError("Unsafe redirect")),
    ("https://afisha.yandex.ru/event/123", TimeoutError()),
])
async def test_no_retry_for_permanent_errors_or_other_providers(opener, url, error):
    opener.open.side_effect = error
    with pytest.raises(SourcePageError):
        await SourceEventClient().fetch(url)
    assert opener.open.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error,reason", [
    (urllib.error.HTTPError(SHORT_URL, 403, "private diagnostic", {}, None), "http_403"),
    (urllib.error.URLError(socket.gaierror("private diagnostic")), "dns"),
    (urllib.error.URLError(ssl.SSLCertVerificationError("private diagnostic")), "tls"),
    (ConnectionRefusedError("private diagnostic"), "connection"),
    (urllib.error.URLError("private diagnostic"), "network"),
])
async def test_html_fetch_error_keeps_only_a_safe_category(opener, error, reason):
    opener.open.side_effect = error
    with pytest.raises(SourceFetchError) as caught:
        await SourceEventClient().fetch(SHORT_URL)
    assert opener.open.call_count == 1
    assert caught.value.reason == reason
    assert "private diagnostic" not in repr(caught.value) and SHORT_URL not in str(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,reason", [
    ("oversized", "size"), ("short", "incomplete"), ("chunked", "incomplete"),
    ("binary", "content_type"), ("charset", "encoding"), ("null-in-charset", "encoding"),
])
async def test_qtickets_does_not_retry_rejected_responses(opener, failure, reason):
    response = _response(SHORT_URL)
    if failure == "oversized":
        response.read.return_value = b"x" * (MAX_PAGE_BYTES + 1)
    elif failure == "short":
        response.length = 5
    elif failure == "chunked":
        response.read.side_effect = IncompleteRead(response.read.return_value)
    elif failure == "binary":
        response.headers.get_content_type.return_value = "image/png"
    elif failure == "charset":
        response.headers.get_content_charset.return_value = "unknown-encoding"
    elif failure == "null-in-charset":
        response.headers.get_content_charset.return_value = "utf-8\x00"
    opener.open.return_value = response
    with pytest.raises(SourceFetchError) as caught:
        await SourceEventClient().fetch(SHORT_URL)
    assert caught.value.reason == reason
    assert opener.open.call_count == 1


@pytest.mark.asyncio
async def test_page_without_facts_is_not_a_transport_failure(opener):
    response = _response(SHORT_URL)
    response.read.return_value = b"<html></html>"
    opener.open.return_value = response
    with pytest.raises(SourcePageError) as caught:
        await SourceEventClient().fetch(SHORT_URL)
    assert type(caught.value) is SourcePageError
    assert opener.open.call_count == 1
