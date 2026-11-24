from __future__ import annotations

import re
from dataclasses import dataclass

from aiogram.types import MessageEntity

from app.models import DEFAULT_CITY, ParsedCaption
from app.services.entities import utf16_offset_to_python_index
from app.services.event_address import is_local_address, same_venue_address
from app.services.source_events import (
    QTICKETS_DOORS, QTICKETS_DOORS_AFTER_TIME, is_calendar_date, is_event_source_url, is_supported_source_url,
    same_event_date,
)
from app.services.venue_service import VenueService


URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
LINK_LABEL_RE = re.compile(
    r"(?:купить\s+(?:билет(?:ы)?|билеты\s+здесь)|билет(?:ы)?(?:\s+здесь)?|"
    r"ссылка\s+на\s+билеты|профиль|подробнее|регистрация)", re.IGNORECASE,
)
TICKET_CTA_RE = re.compile(r"(?:купить|заказать|забронировать)\s+билеты?\b", re.IGNORECASE)
ADDRESS_LINE_RE = re.compile(
    r"^[ \t]*адрес(?:[ \t]+площадки)?[ \t]*(?:[:—–-][ \t]*(?P<address>[^\r\n]*)|(?=\r?$))",
    re.IGNORECASE | re.MULTILINE,
)
TIME_RE = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
MONTHS = "января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"
DATE_RE = re.compile(
    rf"(?<!\d)(?:0?[1-9]|[12]\d|3[01])\s*(?:{MONTHS})(?:\s+\d{{4}})?(?!\w)"
    r"|(?<!\d)(?:0?[1-9]|[12]\d|3[01])[./-](?:0?[1-9]|1[0-2])(?:[./-]\d{2,4})?(?!\d)",
    re.IGNORECASE,
)
EDITOR_CLOCK_RE = re.compile(r"(?<![\d.])(?P<hour>[01]?\d|2[0-3])(?P<separator>[:.])(?P<minute>[0-5]\d)(?!\d|[./-]\d)")
COMPACT_DATES_RE = re.compile(
    rf"(?<![\d:./-])(?:(?:0?[1-9]|[12]\d|3[01])\s*(?:[-–—,]|\b(?:и|или)\b)\s*)+"
    rf"(?:0?[1-9]|[12]\d|3[01])(?:\s*(?:{MONTHS})(?:\s+\d{{4}})?(?!\w)|[./](?:0?[1-9]|1[0-2])(?:[./]\d{{2,4}})?(?![\d:]))",
    re.IGNORECASE,
)
DOOR_RANGE_END_RE = re.compile(rf"[ \t]*(?:до\b|[-–—])[ \t]*{EDITOR_CLOCK_RE.pattern}", re.IGNORECASE)
CLOCK_ROLE_RE = re.compile(
    rf"\b(?:(?P<door>{QTICKETS_DOORS})|время(?:\s+начала)?|начало(?:\s+концерта)?|старт)"
    r"[ \t]*[:—–-]?[ \t]*(?:(?:в|с)[ \t]+)?$", re.IGNORECASE,
)


@dataclass(frozen=True)
class EditorSchedule:
    date: str | None
    time: str | None
    needs_time: bool
    spans: list[tuple[int, int]]
    needs_date: bool = False


def parse_editor_schedule(text: str) -> EditorSchedule:
    dates = list(DATE_RE.finditer(text))
    compact_dates = list(COMPACT_DATES_RE.finditer(text))
    consumed_dates = set()
    times = set()
    spans = []
    for clock in EDITOR_CLOCK_RE.finditer(text):
        if (spans and clock.start() < spans[-1][1]) or any(
            date.start() <= clock.start() < date.end() for date in compact_dates
        ):
            continue
        role = CLOCK_ROLE_RE.search(text[:clock.start()])
        matching_date = next((date for date in dates if date.span() == clock.span()), None)
        if matching_date and not role:
            # A dotted clock that also looks like a date needs a preceding date or a time label.
            earlier_date = any(date not in consumed_dates and date.end() <= clock.start()
                               and re.fullmatch(r"[\s,;]*(?:в\s+)?", text[date.end():clock.start()], re.IGNORECASE)
                               for date in dates)
            if not earlier_date:
                continue
        if matching_date:
            consumed_dates.add(matching_date)
        suffix = QTICKETS_DOORS_AFTER_TIME.match(text, clock.start())
        time = f"{int(clock['hour']):02d}:{clock['minute']}"
        door = (role and role["door"]) or (suffix and (not suffix["entry"] or suffix["entry"].zfill(5) == time))
        if not door:
            times.add(time)
        start = role.start() if role else clock.start()
        preposition = re.search(r"\b(?:в|с)[ \t]+$", text[:start], re.IGNORECASE)
        end = suffix.end() if suffix else clock.end()
        if door and (range_end := DOOR_RANGE_END_RE.match(text, end)):
            end = range_end.end()
        spans.append((preposition.start() if preposition else start, end))

    needs_time = bool(spans) and len(times) != 1
    dates = [date for date in dates if date not in consumed_dates and not any(
        start <= date.start() and date.end() <= end for start, end in spans
    )]
    needs_date = bool(compact_dates) or any(
        not same_event_date(first[0], second[0]) for index, first in enumerate(dates) for second in dates[index + 1:]
    )
    spans.extend(match.span() for match in [*dates, *compact_dates])
    # Conjunctions between two removed clocks belong to the schedule, too.
    ordered = sorted(spans)
    spans.extend((left[1], right[0]) for left, right in zip(ordered, ordered[1:])
                 if re.fullmatch(r"[\s,;—–-]*(?:и|или)[\s,;—–-]*", text[left[1]:right[0]], re.IGNORECASE))
    date = dates[0][0] if dates and not needs_date else None
    return EditorSchedule(date, next(iter(times)) if len(times) == 1 else None, needs_time, spans, needs_date)


def caption_links(
    text: str, entities: list[MessageEntity] | None = None,
) -> list[tuple[str, tuple[int, int] | None]]:
    links = []
    for entity in entities or ():
        if entity.type not in {"url", "text_link"}:
            continue
        start = utf16_offset_to_python_index(text, entity.offset)
        end = utf16_offset_to_python_index(text, entity.offset + entity.length)
        url = entity.url if entity.type == "text_link" else text[start:end]
        if url and URL_RE.fullmatch(url):
            label = re.sub(r"^[^\w]+|[^\w]+$", "", text[start:end])
            line_start = text.rfind("\n", 0, start) + 1
            line_end = text.find("\n", end)
            outside = text[line_start:start] + text[end:line_end if line_end != -1 else len(text)]
            standalone = not any(char.isalnum() for char in outside)
            ticket_cta = standalone and is_supported_source_url(url) and TICKET_CTA_RE.match(label)
            mask = entity.type == "url" or bool(
                URL_RE.fullmatch(text[start:end]) or LINK_LABEL_RE.fullmatch(label) or ticket_cta
            )
            links.append((url, (start, end) if mask else None))
    for match in URL_RE.finditer(text):
        if any(span and span[0] < match.end() and match.start() < span[1] for _, span in links):
            continue
        line_start = text.rfind("\n", 0, match.start()) + 1
        line_end = text.find("\n", match.end())
        if line_end == -1:
            line_end = len(text)
        url = match[0] if text[line_start:line_end].strip() == match[0] else match[0].rstrip(".,!?)")
        links.append((url, match.span()))
    return links


def choose_event_url(links: list[tuple[str, tuple[int, int] | None]]) -> str | None:
    urls = list(dict.fromkeys(url for url, _ in links))
    candidates = [url for url in urls if is_event_source_url(url)] or [
        url for url in urls if not is_supported_source_url(url)
    ]
    return candidates[0] if len(candidates) == 1 else None


class EventParser:
    def __init__(self, venues: VenueService, default_time: str = "19:00") -> None:
        self._venues = venues
        self._default_time = default_time

    async def parse(
        self, caption: str | None, *, city: str | None = None, entities: list[MessageEntity] | None = None,
    ) -> ParsedCaption:
        raw = caption or ""
        links = caption_links(raw, entities)
        spans = [span for _, span in links if span is not None]
        # Keep visible artist and venue names when they're clickable.
        caption_text = self._remove_spans(raw, spans)
        empty_link_lines = []
        for start, end in spans:
            line_start = raw.rfind("\n", 0, start) + 1
            line_end = raw.find("\n", end)
            if line_end == -1:
                line_end = len(raw)
            if not any(char.isalnum() for char in caption_text[line_start:line_end]):
                empty_link_lines.append((line_start, line_end))
        spans.extend(empty_link_lines)
        caption_text = self._remove_spans(caption_text, empty_link_lines)
        address_lines = list(ADDRESS_LINE_RE.finditer(caption_text))
        address_spans = [match.span() for match in address_lines]
        spans.extend(address_spans)
        caption_text = self._remove_spans(caption_text, address_spans)
        schedule = parse_editor_schedule(caption_text)
        date = schedule.date
        invalid_date = date is not None and not is_calendar_date(date)
        spans.extend(schedule.spans)

        venues = self._venues.for_city(city) if city else self._venues
        venue_result = await venues.find_in_text(caption_text)
        venue = None
        unknown_venue_name = None
        if venue_result:
            venue, venue_span = venue_result
            if not venue:
                unknown_venue_name = caption_text[slice(*venue_span)]
            spans.append(venue_span)

        stripped = self._remove_spans(raw, spans)
        lines = [re.sub(r"\s+", " ", line).strip(" ,;:|-–—.") for line in stripped.splitlines()]
        lines = [line for line in lines if line]
        artist: str | None = None
        if venue or unknown_venue_name:
            artist = " ".join(lines) or None
        elif len(lines) >= 2:
            artist, unknown_venue_name = " ".join(lines[:-1]) or None, lines[-1]
        elif lines:
            artist = lines[0]

        city = city or self._venues.city or DEFAULT_CITY
        venue_name = venue.name if venue else unknown_venue_name
        explicit_addresses = [(line["address"] or "").strip() for line in address_lines]
        address = explicit_addresses[0] if explicit_addresses else None
        address_needs_confirmation = address is not None and (
            not is_local_address(address, city, venue_name=venue_name)
            or any(not same_venue_address(address, other, city) for other in explicit_addresses[1:])
        )

        return ParsedCaption(
            raw_caption=raw.strip(),
            artist=artist,
            date=date if not invalid_date else None,
            invalid_date=invalid_date,
            date_needs_confirmation=schedule.needs_date,
            time=schedule.time or self._default_time,
            time_explicit=schedule.time is not None,
            time_needs_confirmation=schedule.needs_time,
            event_url=choose_event_url(links),
            venue=venue,
            venue_address=None if address_needs_confirmation else address,
            address_needs_confirmation=address_needs_confirmation,
            unknown_venue_name=unknown_venue_name,
        )

    @staticmethod
    def _remove_spans(text: str, spans: list[tuple[int, int]]) -> str:
        result = list(text)
        for start, end in spans:
            for index in range(start, end):
                result[index] = " "
        return "".join(result)
