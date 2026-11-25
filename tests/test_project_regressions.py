import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import MessageEntity
from pydantic import SecretStr, ValidationError

from app import main
from app.agent.prompts import description_repeats_schedule
from app.agent.schemas import AgentResult
from app.bot.keyboards import source_choice
from app.models import DraftStatus, PendingEvent
from app.services.entities import utf16_length
from app.services.event_address import is_complete_address, parse_address, same_venue_address
from app.services.event_parser import caption_links, choose_event_url, parse_editor_schedule
from app.services.post_builder import _description_with_exclamation
from app.services.source_events import SourceEvent, is_event_source_url, parse_event_page
from app.services.template_service import TemplateCaptureError, TemplateService


@pytest.mark.parametrize("title", [
    "Группа, 21 ноября, 18:00 (открытие дверей), Клуб",
    "Группа, 21 ноября, 18:00 — открытие дверей, Клуб",
    "Группа, 21 ноября, 18:00 — открытие дверей — Клуб",
    "Группа, 21 ноября, 18:00 (вход с 18:00), Клуб",
    "Группа, 21 ноября, вход с 18:00 до 19:30, Клуб",
    "Группа, 21 и 22 ноября в 19:00, Клуб",
    "Группа, 21, 22, 23 ноября в 19:00, Клуб",
])
def test_qtickets_title_does_not_guess_the_showtime(title):
    event, = parse_event_page("https://qtickets.ru/event/test", f'<meta property="og:title" content="{title}">')
    assert event.venue_name == "Клуб" and event.artist == "Группа"
    assert event.time is None and event.time_needs_confirmation
    if " и " in title or " 23 " in title:
        assert event.date is None


def test_qtickets_distinguishes_showtime_from_a_different_parenthesized_door_clock():
    event, = parse_event_page(
        "https://qtickets.ru/event/test",
        '<meta property="og:title" content="Группа, 21 ноября в 19:00 (вход с 18:00), Клуб">',
    )
    assert event.time == "19:00" and event.venue_name == "Клуб"
    assert not event.time_needs_confirmation


@pytest.mark.parametrize("clocks,expected_time", [
    ("в 25:00", None), ("20:000", None), ("в 20:00", "20:00"),
    ("начало 20:00, вход 25:00", "20:00"), ("начало 20:00, вход 18:30", "20:00"),
])
def test_qtickets_title_rejects_invalid_showtime_without_merging_it_into_venue(clocks, expected_time):
    html = f'<meta property="og:title" content="Артист 21 ноября, {clocks}, Клуб">'
    event, = parse_event_page("https://qtickets.ru/event/test", html)
    assert (event.artist, event.date, event.time, event.venue_name) == ("Артист", "21 ноября", expected_time, "Клуб")
    assert event.time_needs_confirmation == (expected_time is None)


@pytest.mark.parametrize("first,second,equivalent", [
    ("проспект Мира, 1", "Мира проспект 1", True), ("Садовый переулок, 3", "пер. Садовый, 3", True),
    ("пр. Мира, 1", "г. Иркутск, проспект Мира, 1", True),
    ("проезд Мира, 1", "пр. Мира, 1", False), ("ул. Мира, 1", "пр. Мира, 1", False),
    ("г. Ангарск, пр. Мира, 1", "г. Иркутск, проспект Мира, 1", False),
    ("пр. Мира, 1, зал 2", "проспект Мира, 1, зал 3", False),
])
def test_street_type_aliases_keep_distinct_roads_cities_and_units(first, second, equivalent):
    assert same_venue_address(first, second, "Иркутск") == equivalent


@pytest.mark.parametrize(("address", "street"), [
    ("Ангарск, Ленина 7", "Ленина 7"),
    ("Ленина 7, Ангарск", "Ленина 7"),
    ("Ангарск ул. Ленина 7", "ул. Ленина 7"),
    ("Ангарск улица Ленина, 7", "улица Ленина, 7"),
])
def test_compact_street_and_building_exposes_city_for_confirmation(address, street):
    parts = parse_address(address)
    assert parts.possible_city == "Ангарск" and parts.street == street
    assert is_complete_address(parts)


@pytest.mark.parametrize("address", [
    "Иркутск, этаж 2", "Клуб, вход 2", "Улица Ленина, офис 3", "Улица Ленина подъезд 3", "просп. Ленина, вх. 2",
])
def test_unit_number_is_not_a_street_address(address):
    assert not is_complete_address(parse_address(address))


def test_house_number_remains_valid_with_unit_details():
    assert is_complete_address(parse_address("ул. Ленина 7, офис 2"))
    assert is_complete_address(parse_address("ул. Ленина, д. 7 подъезд 2"))
    parts = parse_address("Ленинский проспект, 7")
    assert parts.possible_city is None and is_complete_address(parts)


@pytest.mark.parametrize(("address", "cities", "street"), [
    ("Иркутская область, Ангарск, ул. Ленина, 7", {"Ангарск"}, "ул. Ленина, 7"),
    ("г. Иркутск, ул. Ленина, 7, Ангарск, Иркутская область", {"г. Иркутск", "Ангарск"}, "ул. Ленина, 7"),
    ("Иркутск, Ангарск, ул. Ленина, 7", {"Иркутск", "Ангарск"}, "ул. Ленина, 7"),
    ("ул. Ленина, 7, Ангарск, подъезд 2", {"Ангарск"}, "ул. Ленина, 7, подъезд 2"),
    ("Иркутская обл. Ангарск, ул. Ленина, 7", {"Ангарск"}, "ул. Ленина, 7"),
    ("Иркутская область г. Ангарск ул. Ленина 7", {"г. Ангарск"}, "ул. Ленина 7"),
    ("Ангарск; ул. Ленина, 7", {"Ангарск"}, "ул. Ленина, 7"),
])
def test_region_does_not_hide_city_evidence(address, cities, street):
    parts = parse_address(address)
    assert {city for city in (*parts.cities, parts.possible_city) if city} == cities
    assert parts.street == street


@pytest.mark.parametrize(("text", "date", "time", "needs_time"), [
    ("21 ноября, двери 18:00, начало 19:30", "21 ноября", "19:30", False),
    ("21 ноября, вход с 18:00", "21 ноября", None, True),
    ("21 ноября, вход с 18:00 до 19:30", "21 ноября", None, True),
    ("21 ноября, сбор гостей с 18.05 до 19.10; начало 20:30", "21 ноября", "20:30", False),
    ("21 ноября, двери 18:00–19:30; начало 20:30", "21 ноября", "20:30", False),
    ("18:00 или 20:00", None, None, True),
    ("21 ноября, 20.30", "21 ноября", "20:30", False),
    ("Время 19.05", None, "19:05", False),
    ("21 ноября, 20.05", "21 ноября", "20:05", False),
    ("21.11 в 22.11", "21.11", "22:11", False),
    ("21/11 в 25:3", "21/11", None, True),
    ("21/11 в 25:00 или 20:00", "21/11", None, True),
    ("21.11 в 20:30-22:00", "21.11", None, True),
    ("19.05.2026, 20:30", "19.05.2026", "20:30", False),
    ("19.05", "19.05", None, False),
])
def test_editor_schedule_distinguishes_dates_start_and_door_clocks(text, date, time, needs_time):
    parsed = parse_editor_schedule(text)
    assert (parsed.date, parsed.time, parsed.needs_time) == (date, time, needs_time)


@pytest.mark.parametrize("text", ["Репетиция до полудня", "Музыка до полуночи", "Встреча перенесена с полудня"])
def test_named_clock_does_not_infer_a_showtime_from_a_duration(text):
    parsed = parse_editor_schedule(text)
    assert parsed.time is None and not parsed.needs_time and not parsed.spans


@pytest.mark.parametrize("text", [
    "с 21 по 22 ноября в 19:00", "21–22 ноября в 19:00", "21 и 22 ноября 19:00", "21–22.11 в 19:00",
])
def test_editor_schedule_keeps_clock_while_asking_for_one_date(text):
    schedule = parse_editor_schedule(text)
    assert schedule.date is None and schedule.needs_date
    assert schedule.time == "19:00" and not schedule.needs_time


@pytest.mark.parametrize("text", [
    "21.11-22.11", "21.11-22.11.", "21.11–22.11", "с 21.11 по 22.11", "21.11, 22.11", "21-11-22-11",
    "2026-11-21–2026-11-22.", "Дата:21.11-22.11.", "Дата: 21.11-22.11.",
])
def test_editor_numeric_dates_cannot_supply_a_clock(text):
    schedule = parse_editor_schedule(text)
    assert schedule.date is None and schedule.needs_date
    assert schedule.time is None and not schedule.needs_time


@pytest.mark.parametrize("provider", ["qtickets", "yandex"])
def test_structured_duplicate_status_is_combined_before_session_selection(provider):
    url = "https://qtickets.ru/event/test" if provider == "qtickets" else "https://afisha.yandex.ru/irkutsk/concert/test"
    venue = {"name": "Клуб", "address": "ул. Ленина, 1"}
    item = {"@type": "MusicEvent", "name": "Тест", "startDate": "2026-11-21T19:30:00+08:00", "location": venue}
    versions = [{**item, "eventStatus": "EventCancelled"}, {
        **item, "eventStatus": "EventScheduled", "location": {"name": "Клуб"} if provider == "qtickets" else venue,
    }]
    html = ('<meta property="og:title" content="Тест, 21 ноября 2026, 19:30">'
            '<script>var data = {"singleShowtime":"2026-11-21T19:30:00"};</script>'
            f'<script type="application/ld+json">{json.dumps(versions)}</script>')
    event, = parse_event_page(url, html)
    assert event.event_status == "conflicting"
    if provider == "qtickets":
        assert event.venue_address == "ул. Ленина, 1"
        versions[1]["location"]["address"] = "ул. Ленина, 2"
        html = f'<script type="application/ld+json">{json.dumps(versions)}</script>'
        assert {event.event_status for event in parse_event_page(url, html)} == {"eventcancelled", "eventscheduled"}


@pytest.mark.parametrize("provider", ["qtickets", "yandex"])
@pytest.mark.parametrize("other_city", [None, "Ангарск"])
def test_session_status_uses_equivalent_streets_but_keeps_distinct_cities(provider, other_city):
    url = "https://qtickets.ru/event/test" if provider == "qtickets" else "https://afisha.yandex.ru/irkutsk/concert/test"
    base = {"@type": "MusicEvent", "name": "Группа", "startDate": "2026-11-21T19:30:00+08:00"}
    versions = [
        {**base, "eventStatus": status, "location": {"name": "Клуб", "address": {"streetAddress": address, "addressLocality": city}}}
        for status, address, city in (
            ("EventCancelled", "ул. Ленина, 7", "Иркутск"), ("EventScheduled", "Ленина, 7", other_city),
        )
    ]
    html = ('<meta property="og:title" content="Группа, 21 ноября 2026, 19:30">'
            '<script>var data = {"singleShowtime":"2026-11-21T19:30:00"};</script>'
            f'<script type="application/ld+json">{json.dumps(versions)}</script>')
    options = parse_event_page(url, html)
    if other_city:
        assert {event.event_status for event in options} == {"eventcancelled", "eventscheduled"}
        assert {event.venue_city for event in options} == {"Иркутск", "Ангарск"}
    else:
        event, = options
        assert event.event_status == "conflicting" and event.venue_city == "Иркутск"


@pytest.mark.parametrize(("zone", "date", "time"), [
    ("Asia/Irkutsk", "22 ноября", "00:30"), ("Invalid/Zone", None, None), (None, "21 ноября", "19:30"),
])
def test_qtickets_uses_explicit_venue_zone_for_nonzero_offset(zone, date, time):
    item = {"@type": "Event", "name": "Тест", "startDate": "2026-11-21T19:30:00+03:00",
            "location": {"name": "Клуб", "timeZone": zone}}
    event, = parse_event_page("https://qtickets.ru/event/test", f'<script type="application/ld+json">{json.dumps(item)}</script>')
    assert (event.date, event.time, event.time_needs_confirmation) == (date, time, time is None)


def test_an_explicit_landmark_can_identify_a_venue_without_house_number():
    assert is_complete_address(parse_address("Ориентир: главный вход в городской парк"))
    assert not is_complete_address(parse_address("Ориентир: не знаю"))


@pytest.mark.parametrize("ticket", [
    "https://qtickets.ru/event/123?ref=exact!", "https://spb.qtickets.events/225269-boulevard-depo", "https://example.org/event",
])
@pytest.mark.parametrize("navigation", [
    "https://afisha.yandex.ru/irkutsk", "https://qtickets.ru/organizers/example", "https://qtickets.events/about",
])
def test_navigation_url_cannot_displace_a_supplied_ticket(ticket, navigation):
    assert not is_event_source_url(navigation)
    assert choose_event_url(caption_links(navigation)) is None
    assert choose_event_url(caption_links(f"{navigation}\n{ticket}")) == ticket


def test_template_selects_structural_ticket_line_and_clips_splittable_footer_entities():
    before_footer = "КОНЦЕРТ!\n\nПервые билеты здесь появились заранее.\n\nБилеты здесь\n\n"
    footer = "🎸 Нижний блок"
    sample = before_footer + footer
    bold_offset = utf16_length(sample[:sample.index("Билеты здесь")])
    length = utf16_length(sample) - bold_offset
    template = TemplateService.parse(sample, [MessageEntity(type="bold", offset=bold_offset, length=length)])
    assert template.footer.text == footer
    bold, = template.footer.entities
    assert (bold.type, bold.offset, bold.length) == ("bold", 0, utf16_length(footer))
    with pytest.raises(TemplateCaptureError):
        TemplateService.parse(
            sample, [MessageEntity(type="text_link", offset=bold_offset, length=length, url="https://example.org/old")],
        )
    with pytest.raises(TemplateCaptureError):
        TemplateService.parse("КОНЦЕРТ!\n\nБилеты здесь\n\nБилеты здесь\n\nФутер", [])


def test_source_choices_explain_collisions_by_address_and_artist():
    events = [SourceEvent(
        provider="qtickets", source_url="https://qtickets.ru/event/test", date="21 ноября",
        time="19:00", venue_name="Клуб", artist=name, venue_address=address,
    ) for name, address in [("Группа А", "Первая, 1"), ("Группа Б", "Вторая, 2")]]
    keyboard, details = source_choice(events)
    assert [row[0].text for row in keyboard.inline_keyboard] == [
        "1. 21 ноября · 19:00 · Клуб", "2. 21 ноября · 19:00 · Клуб",
    ]
    assert details == "1. Группа А · Первая, 1\n2. Группа Б · Вторая, 2"


@pytest.mark.parametrize(("description", "date", "time"), [
    ("Встречаемся 21/11 на концерте", "21 ноября", None),
    ("Встречаемся в полдень", None, "12:00"),
    ("Начинаем в полночь", None, "00:00"),
])
def test_equivalent_schedule_is_rejected_in_description(description, date, time):
    assert description_repeats_schedule(description, date, time)


@pytest.mark.parametrize(("description", "repeats"), [
    ("Приходите на концерт 2026-11-21", True),
    ("Концерт начнётся в 19 часов ровно", True),
    ("Начало в 19 ч. 00 мин.", True),
    ("Фестиваль откроется 2026-11-22", False),
    ("Прошлый концерт прошёл 2025-11-21", False),
    ("22 ноября, в 19 ч. 30 мин.", False),
    ("Подготовка заняла 19 часов ровно.", False),
    ("Встречаемся в час ровно", False),
    ("Начало в 7 ч. 00 мин. вечера", True),
    ("Начало в 19 ч. 00 мин. утра", False),
])
def test_exact_iso_dates_and_abbreviated_clocks_in_description(description, repeats):
    assert description_repeats_schedule(description, "21 ноября 2026", "19:00") == repeats


@pytest.mark.parametrize("description,repeats", [
    ("Концерт начнётся в 20 часов по местному времени", True),
    ("Концерт начнётся в двадцать часов по местному времени", True),
    ("Концерт начнётся в 20:00 по местному времени", True),
    ("Подготовка заняла 20 часов по местному времени", False),
    ("Концерт начнётся в 21 час по местному времени", False),
    ("В афише вписали 20 часов работы команды", False),
])
def test_description_detects_spoken_clock_with_local_time_qualifier(description, repeats):
    assert description_repeats_schedule(description, None, "20:00") == repeats


def test_model_contract_rejects_english_prose_and_links(valid_description):
    english = "The musicians will play a lively set with familiar songs and new arrangements. " * 3
    for description in (english, valid_description + " https://example.org/tickets"):
        with pytest.raises(ValidationError):
            AgentResult(artist=None, description=description, age_restriction=None, extra_info=None, warnings=[])


@pytest.mark.asyncio
async def test_age_migration_keeps_only_provenanced_values_from_older_drafts(database):
    pending = PendingEvent(
        telegram_user_id=1, telegram_message_id=10, photo_file_id="file", local_image_path="poster.jpg",
        artist="Артист", date="21 ноября", venue_name="Клуб", venue_address="Улица, 1",
        event_url="https://example.org/event",
    )
    unconfirmed = await database.create_draft(pending, description="", age_restriction="18+", extra_info=None, warnings=[])
    confirmed = await database.create_draft(
        pending.model_copy(update={"age_restriction": "16+", "source_fields": ["age_restriction"]}),
        description="", age_restriction=None, extra_info=None, warnings=[],
    )
    await database.connection.execute("DELETE FROM settings WHERE key='confirmed_age_migration'")
    await database.connection.commit()
    await database.initialize()
    assert (await database.get_draft(unconfirmed.id)).age_restriction is None
    assert (await database.get_draft(confirmed.id)).age_restriction == "16+"


def test_description_indents_each_nonempty_line_once():
    assert _description_with_exclamation("Первая строка\n\t  Вторая строка") == " Первая строка\n Вторая строка!"


@pytest.mark.asyncio
async def test_legacy_finalizing_and_messages_are_migrated(database):
    pending = PendingEvent(
        telegram_user_id=42, telegram_message_id=10, artist="Артист", date="21 ноября",
        venue_name="Клуб", venue_address="Улица, 1", event_url="https://example.org/event",
        photo_file_id="file", local_image_path="poster.jpg",
    )
    draft = await database.create_draft(pending, description="Текст", age_restriction=None, extra_info=None, warnings=[])
    await database.connection.executescript("""
        CREATE TABLE draft_messages (draft_id TEXT NOT NULL, message_id INTEGER NOT NULL,
            PRIMARY KEY (draft_id, message_id));
        ALTER TABLE drafts ADD COLUMN preview_message_id INTEGER;
        ALTER TABLE drafts ADD COLUMN final_message_id INTEGER;
    """)
    await database.connection.executemany("INSERT INTO draft_messages VALUES (?,?)", [(draft.id, 20), (draft.id, 21)])
    await database.connection.execute(
        "UPDATE drafts SET status='FINALIZING', preview_message_id=21, final_message_id=21 WHERE id=?", (draft.id,),
    )
    await database.connection.commit()
    await database.initialize()
    await database.initialize()
    migrated = await database.get_draft(draft.id)
    assert migrated.status == DraftStatus.READY and migrated.verified_message_id == 21
    assert migrated.workflow_message_ids == [10, 20, 21]
    assert await database.pending_verifications(42) == [(draft.id, draft.artist)]


@pytest.mark.asyncio
async def test_invalid_startup_token_does_not_open_sqlite(monkeypatch, tmp_path):
    fake_database = SimpleNamespace(connect=AsyncMock())
    settings = SimpleNamespace(telegram_bot_token=SecretStr("invalid-token"), database_path=tmp_path / "drafts.db")
    monkeypatch.setattr(main, "Settings", lambda: settings)
    monkeypatch.setattr(main, "configure_logging", lambda _: None)
    monkeypatch.setattr(main, "Database", lambda _: fake_database)
    with pytest.raises(SystemExit) as error:
        await main.run()
    assert error.value.code == 2
    fake_database.connect.assert_not_awaited()
