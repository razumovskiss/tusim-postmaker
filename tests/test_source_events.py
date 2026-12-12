import json
from datetime import datetime, timezone

import pytest

from app.models import PendingEvent
from app.services.event_enrichment import EventEnrichmentService, same_venue_address, source_confirmation_text
from app.services.source_events import SourceEvent, UnsupportedSourceError, parse_event_page


YANDEX_HTML = """
<html><head><meta property="og:title" content="Большой концерт 28 ноября 2026">
<script>window.state={"regularity":{"singleShowtime":"2026-11-28T20:30:00"}}</script>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "MusicEvent",
  "name": "Большой концерт",
  "startDate": "2026-11-28T20:30:00+03:00",
  "performer": [{"@type": "MusicGroup", "name": "Тестовая группа"}],
  "location": {
    "@type": "Place",
    "name": "Кроп Арена",
    "address": {"@type": "PostalAddress", "streetAddress": "чужой адрес"}
  },
  "description": "Живой концерт без выдуманных фактов. 16+",
  "image": ["https://example.com/poster.jpg"]
}
</script></head></html>
"""


QTICKETS_HTML = """
<html><head>
<meta property="og:title" content="Билеты на вечеринку Crazy Project PARTY, 18 октября 2026, МЁД. (Ростов-на-Дону)">
<meta property="og:description" content="Музыкальная вечеринка. 18+">
<meta property="og:image" content="https://cdn.qtickets.tech/poster.jpg">
</head></html>
"""


def _pending(**updates) -> PendingEvent:
    values = dict(
        telegram_user_id=1,
        telegram_message_id=2,
        photo_file_id="photo",
        local_image_path="poster.jpg",
        event_url="https://afisha.yandex.ru/rostov-na-donu/concert/test",
        source_url="https://afisha.yandex.ru/rostov-na-donu/concert/test",
    )
    values.update(updates)
    return PendingEvent(**values)


def test_parses_yandex_schema_event():
    event = parse_event_page("https://afisha.yandex.ru/rostov-na-donu/concert/test", YANDEX_HTML)[0]

    assert event.provider == "yandex_afisha"
    assert event.artist == "Тестовая группа"
    assert event.date == "28 ноября"
    assert event.time == "20:30"
    assert event.venue_name == "Кроп Арена"
    assert event.venue_address == "чужой адрес"
    assert event.age_restriction == "16+"


def test_yandex_uses_selected_schedule_instead_of_stale_json_ld_range():
    html = """
    <meta property="og:title" content="Билеты на «МакSим» 03.03.2027 КСК концерт">
    <script type="application/ld+json">{
      "@type":"MusicEvent", "name":"МакSим",
      "startDate":"2025-02-22T21:00:00.000Z",
      "endDate":"2027-03-02T21:00:00.000Z"
    }</script>
    <script>window.state={"regularity":{"singleShowtime":"2027-03-03T20:00:00"}}</script>
    """

    event = parse_event_page("https://afisha.yandex.ru/event/test", html)[0]

    assert event.date == "3 марта"
    assert event.time == "20:00"


@pytest.mark.parametrize("title_date", ["1 декабря 2026", "01.12.2026", "1 декабря"])
def test_yandex_keeps_multiple_public_sessions_for_user_choice(title_date):
    html = f"""
    <meta property="og:title" content="Концерт {title_date}">
    <script type="application/ld+json">
      {{"@type":"Event","name":"Сеанс","startDate":"2020-01-01T00:00:00Z"}}
    </script>
    <script>state=[{{"regularity":{{"singleShowtime":"2026-12-01T21:00:00"}}}},
                   {{"regularity":{{"singleShowtime":"2026-12-01T18:00:00"}}}},
                   {{"regularity":{{"singleShowtime":"2026-12-02T19:00:00"}}}}]</script>
    """

    events = parse_event_page("https://afisha.yandex.ru/event/test", html)

    assert [event.time for event in events] == ["18:00", "21:00"]
    assert {event.date for event in events} == {"1 декабря"}


@pytest.mark.parametrize("association", ["startDate", "regularity", "duplicated_start", None])
def test_yandex_preserves_venue_showtime_pairs(association):
    rows = []
    for venue, time in [("Зал А", "18:00"), ("Зал Б", "21:00")]:
        local = f"2026-12-01T{time}:00"
        row = {
            "@type": "MusicEvent", "name": "Концерт", "location": {"name": venue},
            "startDate": "2020-01-01T00:00:00Z",
        }
        if association == "startDate":
            row["startDate"] = local + "+03:00"
        elif association == "duplicated_start":
            row["startDate"] = "2026-12-01T18:00:00+03:00"
        elif association == "regularity":
            row["regularity"] = {"singleShowtime": local}
        rows.append(row)
    html = f"""
    <meta property="og:title" content="Концерт 1 декабря 2026">
    <script type="application/ld+json">{json.dumps(rows, ensure_ascii=False)}</script>
    <script>state=[{{"singleShowtime":"2026-12-01T21:00:00"}},{{"singleShowtime":"2026-12-01T18:00:00"}}]</script>
    """
    events = parse_event_page("https://afisha.yandex.ru/event/test", html)

    confirmed = association in {"startDate", "regularity"}
    times = ("18:00", "21:00") if confirmed else (None, None)
    assert [(event.venue_name, event.time) for event in events] == list(zip(("Зал А", "Зал Б"), times))
    assert all(event.time_needs_confirmation == (not confirmed) for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(("title_suffix", "schedule", "expected_time", "needs_confirmation"), [
    (" в 21:45", "", "21:45", False),
    ("", "", None, False),
    (" в 21:45", '<script>state={"singleShowtime":"2026-12-01T20:00:00"}</script>', None, True),
])
async def test_yandex_title_time_is_used_when_no_published_schedule_disagrees(
    venue_service, title_suffix, schedule, expected_time, needs_confirmation,
):
    html = f'<meta property="og:title" content="Концерт 1 декабря 2026{title_suffix}">' + schedule
    event, = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert (event.date, event.time, event.time_needs_confirmation) == ("1 декабря", expected_time, needs_confirmation)
    enriched = await EventEnrichmentService(venue_service).apply(_pending(), event)
    assert f"Время: {expected_time or '19:00 (по умолчанию)'}" in source_confirmation_text(enriched).splitlines()


@pytest.mark.parametrize("title", ["Концерт", "Концерт 1 декабря или 2 декабря 2026", "Концерт 31.11.2026"])
def test_yandex_without_unambiguous_public_date_ignores_technical_start(title):
    html = f"""
    <meta property="og:title" content="{title}">
    <script type="application/ld+json">
      {{"@type":"Event","name":"Концерт","startDate":"2020-01-01T00:00:00Z"}}
    </script>
    """
    event, = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert event.date is None and event.time is None
    assert event.artist == "Концерт"


def test_yandex_deduplicates_venue_and_ignores_other_events_showtimes():
    event = {
        "@type": "Event", "name": "Концерт", "location": {"name": "Зал А"},
        "regularity": {"singleShowtime": "2026-12-01T18:00:00"},
    }
    html = f"""
    <meta property="og:title" content="Концерт 1 декабря 2026">
    <script type="application/ld+json">{json.dumps([event, event])}</script>
    <script>otherEvent={{"regularity":{{"singleShowtime":"2026-12-01T21:00:00"}}}}</script>"""
    selected, = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert (selected.venue_name, selected.time, selected.time_needs_confirmation) == ("Зал А", "18:00", False)


def test_yandex_deduplicates_equal_unscoped_events_before_matching_showtime():
    event = {"@type": "Event", "name": "Концерт", "location": {"name": "Зал А"}}
    html = f"""
    <meta property="og:title" content="Концерт 1 декабря 2026">
    <script type="application/ld+json">{json.dumps([event, event])}</script>
    <script>state={{"regularity":{{"singleShowtime":"2026-12-01T18:00:00"}}}}</script>"""
    selected, = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert (selected.time, selected.time_needs_confirmation) == ("18:00", False)


def test_yandex_discards_incomplete_duplicate_and_keeps_distinct_scoped_slots():
    base = {"@type": "Event", "name": "Концерт", "location": {"name": "Зал А", "address": "Улица, 1"}}
    items = [base, *[
        {**base, "regularity": {"singleShowtime": f"2026-12-01T{hour}:00:00"}}
        for hour in (18, 21)
    ]]
    html = f"""
    <meta property="og:title" content="Концерт 1 декабря 2026">
    <script type="application/ld+json">{json.dumps(items)}</script>"""
    events = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert [(event.time, event.time_needs_confirmation) for event in events] == [("18:00", False), ("21:00", False)]


@pytest.mark.parametrize("same_slot", [False, True])
def test_yandex_only_merges_address_information_within_a_session(same_slot):
    bound = {"name": "Клуб", "address": {"streetAddress": "ул. Ленина, 7", "addressLocality": "Иркутск"}}
    items = [
        {"@type": "MusicEvent", "name": "Артист", "location": venue,
         "regularity": {"singleShowtime": f"2026-12-01T{hour}:00:00"}}
        for venue, hour in [(bound, 19), ({"name": "Клуб"}, 19 if same_slot else 21)]
    ]
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    by_time = {event.time: event for event in parse_event_page("https://afisha.yandex.ru/event/test", html)}
    assert (by_time["19:00"].venue_address, by_time["19:00"].venue_city) == ("ул. Ленина, 7", "Иркутск")
    if same_slot:
        assert list(by_time) == ["19:00"]
    else:
        assert (by_time["21:00"].venue_address, by_time["21:00"].venue_city) == (None, None)


@pytest.mark.parametrize("sparse_first", [False, True])
def test_yandex_keeps_known_slot_address_separate_from_a_conflicting_unlinked_place(sparse_first):
    base = {"@type": "MusicEvent", "name": "Артист"}
    sparse = {**base, "location": {"name": "Клуб"}, "regularity": {"singleShowtime": "2026-12-01T19:00:00"}}
    irkutsk = {**base, "startDate": "2026-12-01T19:00:00+08:00", "eventStatus": "EventScheduled",
               "location": {"name": "Клуб", "address": {"streetAddress": "Ленина, 7", "addressLocality": "Иркутск"}}}
    angarsk = {**base, "eventStatus": "EventCancelled",
               "location": {"name": "Клуб", "address": {"streetAddress": "Мира, 1", "addressLocality": "Ангарск"}}}
    items = [sparse, irkutsk, angarsk] if sparse_first else [irkutsk, angarsk, sparse]
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    options = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert {(event.time, event.venue_city, event.event_status) for event in options} == {
        ("19:00", "Иркутск", "eventscheduled"), (None, "Ангарск", "eventcancelled"),
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_yandex_unlinked_places_cannot_assign_location_or_choose_status_for_sparse_slot(reverse):
    base = {"@type": "MusicEvent", "name": "Артист"}
    items = [{**base, "location": {"name": "Клуб"}, "regularity": {"singleShowtime": "2026-12-01T19:00:00"}}]
    items.extend({**base, "eventStatus": status, "location": {"name": "Клуб", "address": {
        "streetAddress": street, "addressLocality": city,
    }}} for status, street, city in [
        ("EventScheduled", "Ленина, 7", "Иркутск"), ("EventCancelled", "Мира, 1", "Ангарск"),
    ])
    if reverse:
        items.reverse()
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    options = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert {(event.time, event.venue_city, event.event_status) for event in options} == {
        ("19:00", None, "conflicting"), (None, "Иркутск", "eventscheduled"), (None, "Ангарск", "eventcancelled"),
    }


def test_yandex_unmatched_scoped_slots_do_not_share_status_or_address():
    base = {"@type": "MusicEvent", "name": "Артист"}
    items = [
        {**base, "location": {"name": "Клуб", "address": "Ленина, 7"}, "eventStatus": "EventCancelled",
         "regularity": {"singleShowtime": "2026-12-02T19:00:00"}},
        {**base, "location": {"name": "Клуб"}, "eventStatus": "EventScheduled",
         "regularity": {"singleShowtime": "2026-12-03T21:00:00"}},
    ]
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    options = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert {(event.time, event.venue_address, event.event_status) for event in options} == {
        (None, "Ленина, 7", "eventcancelled"), (None, None, "eventscheduled"),
    }
    assert all(event.date is None and event.date_year is None for event in options)


def test_yandex_other_scoped_date_cannot_be_offered_as_the_public_session():
    base = {"@type": "MusicEvent", "name": "Артист"}
    items = [
        {**base, "location": {"name": "Зал А", "address": "Ленина, 1"},
         "regularity": {"singleShowtime": "2026-12-01T19:00:00"}},
        {**base, "location": {"name": "Зал Б", "address": "Ленина, 2"}, "eventStatus": "EventCancelled",
         "regularity": {"singleShowtime": "2026-12-02T21:00:00"}},
    ]
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    event, = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert (event.date, event.date_year, event.time, event.venue_name, event.event_status) == (
        "1 декабря", 2026, "19:00", "Зал А", None,
    )


@pytest.mark.parametrize("metadata_id,expected", [
    ("#cancelled", {("19:00", "eventscheduled"), (None, "eventcancelled")}),
    ("#active", {("19:00", "conflicting")}), (None, {("19:00", "conflicting")}),
])
def test_yandex_unscoped_status_keeps_explicit_identity_without_using_technical_date(metadata_id, expected):
    base = {"@type": "MusicEvent", "name": "Артист", "location": {"name": "Клуб", "address": "Ленина, 7"}}
    items = [
        {**base, "@id": "#active", "eventStatus": "EventScheduled",
         "regularity": {"singleShowtime": "2026-12-01T19:00:00"}},
        {**base, "@id": metadata_id, "eventStatus": "EventCancelled", "startDate": "2026-12-03T19:00:00+08:00"},
        {**base, "@id": "#earlier", "eventStatus": "EventCancelled",
         "regularity": {"singleShowtime": "2026-11-30T19:00:00"}},
    ]
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    events = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert {(event.time, event.event_status) for event in events} == expected


@pytest.mark.parametrize("technical_clock,metadata_id,metadata_address,expected", [
    ("11:00:00Z", "#active", None, {("19:00", "conflicting")}),
    ("10:00:00Z", "#active", "Ленина, 7", {("19:00", "eventscheduled"), (None, "eventcancelled")}),
    ("11:00:00Z", "#cancelled", "Ленина, 7", {("19:00", "eventscheduled"), (None, "eventcancelled")}),
])
def test_yandex_technical_instant_can_only_reconcile_status_for_the_same_scoped_id(
    technical_clock, metadata_id, metadata_address, expected,
):
    base = {"@type": "MusicEvent", "name": "Артист"}
    items = [
        {**base, "@id": "#active", "eventStatus": "EventScheduled", "description": "Описание сеанса",
         "location": {"name": "Клуб", "address": "Ленина, 7"}, "regularity": {"singleShowtime": "2026-12-01T19:00:00+08:00"}},
        {**base, "@id": metadata_id, "eventStatus": "EventCancelled", "description": "Описание технической записи",
         "startDate": f"2026-12-01T{technical_clock}",
         "location": {"name": "Клуб", "address": metadata_address} if metadata_address else None},
    ]
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    events = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert {(event.time, event.event_status) for event in events} == expected
    active = next(event for event in events if event.time == "19:00")
    assert (active.date, active.venue_address, active.description) == ("1 декабря", "Ленина, 7", "Описание сеанса")


@pytest.mark.parametrize("cancelled_identity,cancelled_hour,expected_statuses", [
    ("#concert", 19, {"conflicting"}),
    ("#another", 19, {"eventcancelled", "eventscheduled"}),
    ("#concert", 21, {"eventcancelled", "eventscheduled"}),
])
def test_yandex_reconciles_sparse_versions_only_with_the_same_scoped_identity_and_slot(
    cancelled_identity, cancelled_hour, expected_statuses,
):
    base = {"@type": "MusicEvent", "name": "Артист"}
    items = [
        {**base, "@id": cancelled_identity, "eventStatus": "EventCancelled",
         "regularity": {"singleShowtime": f"2026-12-01T{cancelled_hour}:00:00"}},
        {**base, "@id": "#concert", "eventStatus": "EventScheduled",
         "location": {"name": "Клуб", "address": "ул. Ленина, 7"},
         "regularity": {"singleShowtime": "2026-12-01T19:00:00"}},
    ]
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    events = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert len(events) == len(expected_statuses)
    assert {event.event_status for event in events} == expected_statuses
    if len(events) == 1:
        assert (events[0].venue_name, events[0].venue_address, events[0].time) == ("Клуб", "ул. Ленина, 7", "19:00")


@pytest.mark.parametrize("cancelled,active,address,expected", [
    ("2026-12-01T11:00:00Z", "2026-12-01T19:00:00+08:00", None, {("19:00", "conflicting")}),
    ("2026-12-01T11:00:00Z", "2026-12-01T19:00:00+08:00", "Ленина, 7", {("19:00", "conflicting")}),
    ("2026-11-30T16:30:00Z", "2026-12-01T00:30:00+08:00", None, {("00:30", "conflicting")}),
    ("2026-12-01T19:00:00+03:00", "2026-12-01T19:00:00+08:00", "Ленина, 7",
     {("19:00", "eventcancelled"), ("19:00", "eventscheduled")}),
])
def test_yandex_scoped_status_uses_aware_instant_before_public_date_filtering(cancelled, active, address, expected):
    base = {"@type": "MusicEvent", "name": "Артист", "@id": "#concert"}
    items = [
        {**base, "eventStatus": "EventCancelled", "regularity": {"singleShowtime": cancelled},
         "location": {"name": "Клуб", "address": address} if address else None},
        {**base, "eventStatus": "EventScheduled", "regularity": {"singleShowtime": active},
         "location": {"name": "Клуб", "address": "Ленина, 7"}},
    ]
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    events = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert {(event.time, event.event_status) for event in events} == expected


@pytest.mark.parametrize("slot,zone,expected", [
    ("2026-12-01T11:00:00Z", None, None), ("2026-12-01T19:00:00+08:00", None, "19:00"),
    ("2026-12-01T19:00:00", None, "19:00"), ("2026-12-01T11:00:00.000Z", "Asia/Irkutsk", "19:00"),
])
def test_yandex_scoped_clock_requires_local_evidence(slot, zone, expected):
    item = {"@type": "MusicEvent", "name": "Артист", "regularity": {"singleShowtime": slot}, "timeZone": zone}
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(item)}</script>')
    event, = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert (event.date, event.time, event.time_needs_confirmation) == ("1 декабря", expected, expected is None)


@pytest.mark.parametrize("cancelled_time,active_location,expected_statuses", [
    ("19:00:00+08:00", None, {"conflicting"}),
    ("19:00:00", {"name": "Клуб"}, {"conflicting"}),
    ("18:00:00+08:00", {"name": "Клуб"}, {"eventcancelled", "eventscheduled"}),
])
def test_qtickets_stable_identity_requires_same_slot_even_for_sparse_records(cancelled_time, active_location, expected_statuses):
    base = {"@type": "MusicEvent", "@id": "#concert", "name": "Артист"}
    items = [
        {**base, "eventStatus": "EventCancelled", "startDate": f"2026-12-01T{cancelled_time}"},
        {**base, "eventStatus": "EventScheduled", "startDate": "2026-12-01T19:00:00+08:00", "location": active_location},
    ]
    events = parse_event_page("https://qtickets.ru/event/test", f'<script type="application/ld+json">{json.dumps(items)}</script>')
    assert len(events) == len(expected_statuses)
    assert {event.event_status for event in events} == expected_statuses


@pytest.mark.parametrize("cancelled_time,cancelled_city,expected", [
    ("11:00:00Z", "Иркутск", {("19:00", "conflicting")}),
    ("14:00:00+03:00", "Иркутск", {(None, "conflicting")}),
    ("19:00:00+03:00", "Иркутск", {("19:00", "eventcancelled"), ("19:00", "eventscheduled")}),
    ("11:00:00Z", "Ангарск", {(None, "eventcancelled"), ("19:00", "eventscheduled")}),
])
def test_qtickets_complete_versions_require_the_same_instant_and_compatible_location(cancelled_time, cancelled_city, expected):
    base = {"@type": "MusicEvent", "@id": "#concert", "name": "Артист"}

    def record(time, city, status):
        return {**base, "eventStatus": status, "startDate": f"2026-12-01T{time}", "location": {
            "name": "Клуб", "address": {"streetAddress": "ул. Ленина, 7", "addressLocality": city},
        }}

    items = [record(cancelled_time, cancelled_city, "EventCancelled"), record("19:00:00+08:00", "Иркутск", "EventScheduled")]
    events = parse_event_page("https://qtickets.ru/event/test", f'<script type="application/ld+json">{json.dumps(items)}</script>')
    assert {(event.time, event.event_status) for event in events} == expected


@pytest.mark.parametrize("provider", ["qtickets", "yandex"])
@pytest.mark.parametrize("cancelled_id,active_id,cancelled_time,address,expected", [
    (None, "#current", "11:00:00Z", "улица Ленина, 7", {("19:00", "conflicting")}),
    (None, None, "11:00:00Z", "улица Ленина, 7", {("19:00", "conflicting")}),
    ("#earlier", "#current", "19:00:00+08:00", "улица Ленина, 7",
     {("19:00", "eventcancelled"), ("19:00", "eventscheduled")}),
    (None, "#current", "11:00:00Z", "улица Ленина, 8", {(None, "eventcancelled"), ("19:00", "eventscheduled")}),
    (None, "#current", "11:00:00Z", None, {(None, "eventcancelled"), ("19:00", "eventscheduled")}),
    (None, "#current", "10:00:00Z", "улица Ленина, 7", {(None, "eventcancelled"), ("19:00", "eventscheduled")}),
])
def test_absolute_start_requires_complete_identity_when_a_provider_record_has_no_id(
    provider, cancelled_id, active_id, cancelled_time, address, expected,
):
    def item(identifier, clock, address, status):
        instant = f"2026-12-01T{clock}"
        schedule = {"startDate": instant} if provider == "qtickets" else {"regularity": {"singleShowtime": instant}}
        return {"@type": "MusicEvent", "@id": identifier, "name": "Артист", **schedule,
                "eventStatus": status, "location": {"name": "Клуб", "address": address}}

    items = [item(cancelled_id, cancelled_time, address, "EventCancelled"),
             item(active_id, "19:00:00+08:00", "ул. Ленина, 7", "EventScheduled")]
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    url = "https://qtickets.ru/event/test" if provider == "qtickets" else "https://afisha.yandex.ru/event/test"
    events = parse_event_page(url, html)
    assert {(event.time, event.event_status) for event in events} == expected


@pytest.mark.parametrize("provider", ["qtickets", "yandex"])
@pytest.mark.parametrize("unknown_status,expected", [
    ("EventScheduled", {"eventcancelled", "eventscheduled"}), ("EventCancelled", None),
])
def test_status_without_an_id_cannot_bridge_explicit_provider_sessions(provider, unknown_status, expected):
    def item(identifier, clock, status):
        instant = f"2026-12-01T{clock}"
        schedule = {"startDate": instant} if provider == "qtickets" else {"regularity": {"singleShowtime": instant}}
        return {"@type": "MusicEvent", "@id": identifier, "name": "Артист", **schedule,
                "eventStatus": status, "location": {"name": "Клуб", "address": "Ленина, 7"}}

    items = [item(None, "11:00:00Z", unknown_status), item("#cancelled", "19:00:00+08:00", "EventCancelled"),
             item("#active", "19:00:00+08:00", "EventScheduled")]
    html = ('<meta property="og:title" content="Концерт 1 декабря 2026">'
            f'<script type="application/ld+json">{json.dumps(items)}</script>')
    url = "https://qtickets.ru/event/test" if provider == "qtickets" else "https://afisha.yandex.ru/event/test"
    events = parse_event_page(url, html)
    if expected is None:
        assert any(event.event_status == "conflicting" for event in events)
    else:
        assert len(events) == 2 and {event.event_status for event in events} == expected


def test_yandex_title_time_wins_when_published_alongside_technical_start():
    html = """
    <meta property="og:title" content="Концерт 1 декабря 2026 в 21:00">
    <script type="application/ld+json">
      {"@type":"Event","name":"Концерт","startDate":"2026-12-01T18:00:00+03:00"}
    </script>
    <script>state=[{"singleShowtime":"2026-12-01T18:00:00"},{"singleShowtime":"2026-12-01T21:00:00"}]</script>"""
    event, = parse_event_page("https://afisha.yandex.ru/event/test", html)
    assert (event.date, event.date_year, event.time, event.time_needs_confirmation) == ("1 декабря", 2026, "21:00", False)


@pytest.mark.parametrize(("start", "zone", "date", "time"), [
    ("2026-12-01T00:30:00+07:00", None, "1 декабря", "00:30"),
    ("2026-11-30T17:30:00Z", "Asia/Krasnoyarsk", "1 декабря", "00:30"),
    ("2026-11-30T17:30:00+00:00", "Unknown/City", None, None),
    ("2026-11-30T17:30:00Z", None, None, None),
])
def test_qtickets_keeps_local_clock_at_midnight(start, zone, date, time):
    data = {"@type": "MusicEvent", "name": "Концерт", "startDate": start, "location": {"timeZone": zone}}
    html = f'<script type="application/ld+json">{json.dumps(data)}</script>'
    event, = parse_event_page("https://qtickets.ru/event/123", html)
    assert (event.date, event.time) == (date, time)
    assert event.time_needs_confirmation == (time is None)


def test_parses_qtickets_open_graph_fallback():
    event = parse_event_page("https://qtickets.ru/event/123", QTICKETS_HTML)[0]

    assert event.provider == "qtickets"
    assert event.artist == "Crazy Project PARTY"
    assert event.date == "18 октября"
    assert event.time is None
    assert event.venue_name == "МЁД"
    assert event.age_restriction == "18+"


@pytest.mark.parametrize(("metadata_date", "metadata_venue", "expected_time"), [
    ("12 декабря 2026", "Клуб", "21:00"),
    ("12 декабря 2027", "Клуб", None),
    ("12 декабря 2026", "Другой зал", None),
])
def test_qtickets_combines_metadata_only_when_calendar_date_and_venue_are_compatible(
    metadata_date, metadata_venue, expected_time,
):
    html = f"""
    <meta property="og:title" content="Артист {metadata_date}, {metadata_venue} в 21:00">
    <script type="application/ld+json">
      {{"@type":"Event","name":"Артист","startDate":"2026-12-12","location":{{"name":"Клуб"}}}}
    </script>"""
    event, = parse_event_page("https://qtickets.ru/event/test", html)
    assert (event.date, event.date_year, event.venue_name) == ("12 декабря", 2026, "Клуб")
    assert (event.time, event.time_needs_confirmation) == (expected_time, expected_time is None)


@pytest.mark.parametrize(("title", "time"), [
    ("Двери в 18:00 — Группа А 12 декабря 2026, Клуб в 21:00", "21:00"),
    ("Группа А 12 декабря 2026, Клуб в 18:00 и 21:00", None),
    ("Группа А 12 декабря 2026, Клуб — двери в 18:00", None),
    ("Билеты на концерт Группа А 12 декабря 2026, Клуб (Вход с 18:00)", None),
    ("Билеты на концерт Группа А 12 декабря 2026, Клуб (Двери открываются в 18:00)", None),
    ("Группа А 12 декабря 2026, Клуб в 21:00 (Двери открываются в 18:00)", "21:00"),
    ("Группа Б 12 декабря 2026, Клуб в 21:00", None),
])
def test_qtickets_reconciles_artists_and_distinguishes_doors_from_showtime(title, time):
    html = f"""
    <meta property="og:title" content="{title}">
    <script type="application/ld+json">
      {{"@type":"Event","name":"Группа А","startDate":"2026-12-12","location":{{"name":"Клуб"}}}}
    </script>"""
    event, = parse_event_page("https://qtickets.ru/event/test", html)
    assert (event.artist, event.venue_name) == ("Группа А", "Клуб")
    assert (event.time, event.time_needs_confirmation) == (time, time is None)


@pytest.mark.parametrize(("address", "city"), [
    ("ул. Арбат, д. 12А, Москва, Россия", "Москва"),
    ("Ленинский р-н, ул. Ленина, 1", None),
    ("мкр. Солнечный, ул. Байкальская, 5", None),
    ("ул. Байкальская, 5, микрорайон Солнечный", None),
])
def test_source_distinguishes_city_from_district_in_string_address(address, city):
    structured = {"@type": "Event", "name": "Концерт", "location": {"name": "Клуб", "address": address}}
    html = f'<script type="application/ld+json">{json.dumps(structured)}</script>'
    event, = parse_event_page("https://qtickets.ru/event/test", html)
    assert event.venue_city == city


def test_venue_address_matching_ignores_own_city_suffix():
    assert same_venue_address("ул. Ленина, 1, Иркутск", "Ленина, 1", "Иркутск")
    assert not same_venue_address("ул. Ленина, 1, Москва", "Ленина, 1", "Иркутск")


def test_district_locality_does_not_override_explicit_city_in_street_address():
    html = """
    <script type="application/ld+json">
      {"@type":"Event","name":"Концерт","location":{"name":"Клуб","address":{
        "addressLocality":"Ленинский район","streetAddress":"ул. Ленина, 1, Иркутск"}}}
    </script>"""
    event, = parse_event_page("https://qtickets.ru/event/test", html)
    assert event.venue_city == "Иркутск"


def test_rejects_non_allowlisted_source():
    with pytest.raises(UnsupportedSourceError):
        parse_event_page("https://example.com/event", YANDEX_HTML)


@pytest.mark.asyncio
async def test_enrichment_uses_known_venue_and_page_facts(venue_service):
    source = parse_event_page("https://afisha.yandex.ru/rostov-na-donu/concert/test", YANDEX_HTML)[0]
    source.venue_address = "14-я Линия, 84"
    enriched = await EventEnrichmentService(venue_service).apply(_pending(), source)

    assert enriched.artist == "Тестовая группа"
    assert enriched.date == "28 ноября"
    assert enriched.time == "20:30"
    assert enriched.venue_key == "krop"
    assert enriched.venue_name == "Кроп Арена"
    assert enriched.venue_address == "ул. 14-я Линия, 84"
    assert enriched.source_enriched is True
    assert enriched.source_confirmed is False
    assert enriched.venue_save_decided is True


@pytest.mark.asyncio
async def test_explicit_user_facts_win_over_source(venue_service):
    source = SourceEvent(
        provider="yandex_afisha",
        source_url="https://afisha.yandex.ru/event",
        artist="Со страницы",
        date="28 ноября 2026",
        time="20:30",
        venue_name="Кроп Арена",
        venue_address="чужой адрес",
        fetched_at=datetime.now(timezone.utc),
    )
    pending = _pending(
        artist="От пользователя",
        date="29 ноября",
        time="21:00",
        user_fields=["artist", "date", "time"],
    )

    enriched = await EventEnrichmentService(venue_service).apply(pending, source)

    assert enriched.artist == "От пользователя"
    assert enriched.date == "29 ноября"
    assert enriched.time == "21:00"


@pytest.mark.asyncio
async def test_unknown_source_venue_reuses_page_address(venue_service):
    source = SourceEvent(
        provider="qtickets",
        source_url="https://qtickets.ru/event/123",
        artist="Артист",
        date="1 декабря 2026",
        venue_name="Новая площадка",
        venue_address="ул. Новая, 1",
    )

    enriched = await EventEnrichmentService(venue_service).apply(_pending(), source)

    assert enriched.unknown_venue_name == "Новая площадка"
    assert enriched.venue_address == "ул. Новая, 1"
    assert enriched.venue_save_decided is False


@pytest.mark.asyncio
async def test_source_provenance_is_persisted_with_draft(database):
    fetched_at = datetime.now(timezone.utc)
    pending = _pending(
        artist="Артист",
        date="1 декабря 2026",
        time="20:00",
        venue_name="Площадка",
        venue_address="ул. Новая, 1",
        source_provider="qtickets",
        source_description="Проверенное описание страницы.",
        source_fetched_at=fetched_at,
        source_fields=["artist", "date", "venue_name"],
        age_restriction="16+",
    )

    draft = await database.create_draft(
        pending,
        description="Описание.",
        age_restriction=None,
        extra_info=None,
        warnings=[],
    )
    restored = await database.get_draft(draft.id)

    assert restored.source_provider == "qtickets"
    assert restored.source_description == "Проверенное описание страницы."
    assert restored.source_fetched_at == fetched_at
    assert restored.source_fields == ["artist", "date", "venue_name"]
    assert restored.age_restriction == "16+"
