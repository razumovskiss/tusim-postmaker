from __future__ import annotations

import re
from dataclasses import dataclass

from aiogram.types import MessageEntity

from app.models import DEFAULT_CITY, ParsedCaption
from app.services.entities import utf16_offset_to_python_index
from app.services.event_address import is_local_address, looks_like_address_line, same_venue_address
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
CAPTION_FIELD_RE = re.compile(r"^(?:артист|дата|время|начало|место|площадка)(?:\s+[^:—–-]+)?\s*[:—–-]", re.IGNORECASE)
TIME_RE = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
PROMO_CODE_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9_-]{0,63}")
MONTHS = "января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"
WORD_DATE = rf"\d{{1,2}}\s*(?:{MONTHS})(?:\s+\d{{4}})?(?!\w)"
NUMERIC_DATE = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}(?:[./-]\d{1,2}[./-]\d{2,4}|[/-]\d{1,2}|\.(?:0?[1-9]|1[0-2])))"
DATE_RE = re.compile(
    rf"(?<!\d){WORD_DATE}|(?<![\d:./-]){NUMERIC_DATE}(?![\d:]|[./-]\d)",
    re.IGNORECASE,
)
DATE_LABEL_RE = re.compile(r"\bдата(?:[ \t]+мероприятия)?[ \t]*[:—–-]?[ \t]*", re.IGNORECASE)
LABELED_DATE_RE = re.compile(rf"(?:{WORD_DATE}|{NUMERIC_DATE}|\d{{1,2}}\.\d{{1,2}})(?![\d:]|[./-]\d)", re.IGNORECASE)
DATE_RANGE_RE = re.compile(
    rf"(?<![\d.:/-])(?:{DATE_LABEL_RE.pattern})?(?:\bс[ \t]+)?"
    rf"(?:{NUMERIC_DATE}|{WORD_DATE})\s*(?:[-‐‑‒–—−]|\bпо\b)\s*"
    rf"(?:{NUMERIC_DATE}|{WORD_DATE})(?![\d:]|[./-]\d)", re.IGNORECASE,
)
EDITOR_CLOCK_RE = re.compile(
    r"(?<![\d.])(?P<hour>\d{1,2})(?:\.(?P<dotted>\d{1,2})(?!\d|[./-]\d)|:(?P<minute>\d*))",
)
_SPOKEN_HOURS = {word: hour for hour, word in enumerate((
    "ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять", "десять",
    "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать", "семнадцать",
    "восемнадцать", "девятнадцать", "двадцать", "двадцать один", "двадцать два", "двадцать три",
))}
_SPOKEN_HOUR = r"\d{1,2}|час|" + "|".join(sorted(_SPOKEN_HOURS, key=len, reverse=True))
_SPOKEN_MINUTES = {**_SPOKEN_HOURS, "одна": 1, "одну": 1, "две": 2}
for tens, word in enumerate(("двадцать", "тридцать", "сорок", "пятьдесят"), start=2):
    _SPOKEN_MINUTES[word] = tens * 10
    for unit, value in _SPOKEN_HOURS.items():
        if 0 < value < 10:
            _SPOKEN_MINUTES[f"{word} {unit}"] = tens * 10 + value
    _SPOKEN_MINUTES.update({f"{word} одна": tens * 10 + 1, f"{word} одну": tens * 10 + 1, f"{word} две": tens * 10 + 2})
_SPOKEN_MINUTE = r"\d+|" + "|".join(sorted(_SPOKEN_MINUTES, key=len, reverse=True))
_DAY_PERIOD = r"утра|дня|вечера|ночи"
_NAMED_CLOCKS = {"полдень": "12:00", "полночь": "00:00"}
SPOKEN_CLOCK_RE = re.compile(
    rf"(?<![\w.])(?:(?P<hour>{_SPOKEN_HOUR})(?:[ \t]+(?:час(?:а|ов)?|ч\.?)"
    rf"(?:[ \t]+(?P<minutes>{_SPOKEN_MINUTE})[ \t]+(?:минут(?:а|у|ы)?|мин\.?))?(?:[ \t]+(?P<listed_period>{_DAY_PERIOD}))?"
    rf"|[ \t]+(?P<bare_period>{_DAY_PERIOD}))"
    rf"|(?P<named>{'|'.join(_NAMED_CLOCKS)})|половине[ \t]+[а-яё]+(?:[ \t]+(?:{_DAY_PERIOD}))?)"
    rf"(?!\w)(?:[ \t]+по[ \t]+местному[ \t]+времени\b)?",
    re.IGNORECASE,
)
COMPACT_DATES_RE = re.compile(
    rf"(?<![\d:./-])(?:\bс[ \t]+)?(?:(?:0?[1-9]|[12]\d|3[01])\s*(?:[-–—,]|\b(?:и|или|по)\b)\s*)+"
    rf"(?:0?[1-9]|[12]\d|3[01])(?:\s*(?:{MONTHS})(?:\s+\d{{4}})?(?!\w)|[./](?:0?[1-9]|1[0-2])(?:[./]\d{{2,4}})?(?![\d:]))",
    re.IGNORECASE,
)
DOOR_RANGE_CONNECTOR_RE = re.compile(r"[ \t]*(?:до\b|[-–—])[ \t]*", re.IGNORECASE)
CLOCK_PREPOSITION_RE = re.compile(r"\bв[ \t]+$", re.IGNORECASE)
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


def _spoken_clock_value(clock: re.Match[str]) -> str | None:
    if named := clock["named"]:
        return _NAMED_CLOCKS[named.casefold()]
    raw = clock["hour"]
    if raw is None:
        return None
    raw = raw.casefold()
    hour = int(raw) if raw.isdecimal() else _SPOKEN_HOURS.get(raw, 1)
    raw_minutes = (clock["minutes"] or "ноль").casefold()
    minute = int(raw_minutes) if raw_minutes.isdecimal() and len(raw_minutes) <= 2 else _SPOKEN_MINUTES.get(raw_minutes)
    if minute is None or minute >= 60:
        return None
    period = (clock["listed_period"] or clock["bare_period"] or "").casefold()
    if period == "ночи" and hour == 12:
        hour = 0
    elif (period == "дня" and 1 <= hour <= 5) or (period == "вечера" and 5 <= hour < 12):
        hour += 12
    elif not ((period == "утра" and 1 <= hour < 12) or (period == "ночи" and 1 <= hour <= 5)
              or (period == "дня" and hour == 12) or (not period and (hour == 0 or 13 <= hour <= 23))):
        return None
    return f"{hour:02d}:{minute:02d}"


def parse_editor_schedule(text: str, *, time_reply: bool = False) -> EditorSchedule:
    date_ranges = list(DATE_RANGE_RE.finditer(text))
    date_ranges.extend(match for match in COMPACT_DATES_RE.finditer(text) if not any(
        match.start() < interval.end() and interval.start() < match.end() for interval in date_ranges
    ))
    matches = {date.span(): date for date in DATE_RE.finditer(text)}
    labels = {}
    for label in DATE_LABEL_RE.finditer(text):
        if date := LABELED_DATE_RE.match(text, label.end()):
            matches[date.span()] = date
            labels[date.span()] = (label.start(), date.end())
    dates = [date for date in sorted(matches.values(), key=lambda match: match.start()) if not any(
        date.start() < interval.end() and interval.start() < date.end() for interval in date_ranges
    )]
    consumed_dates = set()
    times = set()
    showtime_positions = []
    invalid_clock = False
    spans = []
    clocks = sorted([*EDITOR_CLOCK_RE.finditer(text), *SPOKEN_CLOCK_RE.finditer(text)], key=lambda match: match.start())
    for index, clock in enumerate(clocks):
        if clock.span() in labels or (spans and clock.start() < spans[-1][1]) or any(
            interval.start() < clock.end() and clock.start() < interval.end() for interval in date_ranges
        ):
            continue
        role = CLOCK_ROLE_RE.search(text[:clock.start()])
        preposition = CLOCK_PREPOSITION_RE.search(text[:role.start() if role else clock.start()])
        spoken = clock.re is SPOKEN_CLOCK_RE
        groups = clock.groupdict()
        dotted = groups.get("dotted")
        minute = dotted or groups.get("minute") or ""
        if not (role or preposition or time_reply) and (spoken or not minute):
            after_date = any(date.end() <= clock.start() and re.fullmatch(r"[\s,;]*", text[date.end():clock.start()])
                             for date in [*dates, *date_ranges])
            if not after_date:
                continue
        matching_date = next((date for date in dates if date.span() == clock.span()), None)
        hour = None if spoken else int(clock["hour"])
        if spoken:
            time = _spoken_clock_value(clock)
        else:
            time = f"{hour:02d}:{minute}" if hour < 24 and len(minute) == 2 and int(minute) < 60 else None
        prefer_clock = time_reply
        if matching_date and time_reply and index + 1 < len(clocks):
            following = clocks[index + 1]
            separator = text[clock.end():following.start()]
            prefer_clock = not (
                re.fullmatch(r"[\s,;]*(?:в[ \t]+)?", separator, re.IGNORECASE)
                and (following.groupdict().get("minute") is not None or CLOCK_PREPOSITION_RE.search(separator))
            )
        if dotted and (matching_date or time is None) and not (role or preposition or prefer_clock):
            # A dotted clock that also looks like a date needs a preceding date or a time label.
            earlier_date = any(date not in consumed_dates and date.end() <= clock.start()
                               and re.fullmatch(r"[\s,;]*", text[date.end():clock.start()])
                               and (not matching_date or "." not in date[0])
                               for date in [*dates, *date_ranges])
            if not earlier_date:
                continue
        if matching_date:
            consumed_dates.add(matching_date)
        suffix = QTICKETS_DOORS_AFTER_TIME.match(text, clock.start())
        door = (role and role["door"]) or (suffix and (not suffix["entry"] or suffix["entry"].zfill(5) == time))
        if not door:
            showtime_positions.append(clock.start())
            if time is not None:
                times.add(time)
            else:
                invalid_clock = True
        start = role.start() if role else clock.start()
        end = suffix.end() if suffix else clock.end()
        if door and (connector := DOOR_RANGE_CONNECTOR_RE.match(text, end)) and index + 1 < len(clocks):
            following = clocks[index + 1]
            if connector.end() == following.start():
                end = following.end()
        spans.append((preposition.start() if preposition else start, end))

    dates = [date for date in dates if date not in consumed_dates and not any(
        start <= date.start() and date.end() <= end for start, end in spans
    )]
    needs_date = bool(date_ranges) or any(
        not same_event_date(first[0], second[0]) for index, first in enumerate(dates) for second in dates[index + 1:]
    )
    date_matches = [*dates, *date_ranges]
    # A clock following one date range can apply to every date in that range.
    # Clocks in a list of separate dates cannot be assigned to a chosen day.
    time_tied_to_option = needs_date and bool(showtime_positions) and (
        len(date_matches) > 1 or min(showtime_positions) < date_matches[0].end()
    )
    needs_time = bool(spans) and (len(times) != 1 or invalid_clock or time_tied_to_option)
    spans.extend(labels.get(match.span(), match.span()) for match in date_matches)
    # Conjunctions between two removed clocks belong to the schedule, too.
    ordered = sorted(spans)
    spans.extend((left[1], right[0]) for left, right in zip(ordered, ordered[1:])
                 if re.fullmatch(r"[\s,;—–-]*(?:и|или)[\s,;—–-]*", text[left[1]:right[0]], re.IGNORECASE))
    date = dates[0][0] if dates and not needs_date else None
    return EditorSchedule(date, next(iter(times)) if times and not needs_time else None, needs_time, spans, needs_date)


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
            # Telegram may auto-link just the domain or the first part of a
            # catalog slug. An explicit text_link always owns its destination.
            visible = URL_RE.match(text, start)
            if (visible and visible.end() > end and "?" not in text[start:end] and "#" not in text[start:end]
                    and _WRAPPED_QTICKETS.fullmatch(visible[0])):
                end = visible.end()
                if entity.type == "url":
                    url = visible[0]
            label = re.sub(r"^[^\w]+|[^\w]+$", "", text[start:end])
            line_start = text.rfind("\n", 0, start) + 1
            line_end = text.find("\n", end)
            if entity.type == "text_link" and is_supported_source_url(url):
                line = text[line_start:line_end if line_end != -1 else len(text)]
                if re.fullmatch(r"[^\w]*билеты\s+здесь[^\w]*", line, re.IGNORECASE):
                    links.append((url, (line_start, line_start + len(line))))
                    continue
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


_WRAPPED_QTICKETS = re.compile(
    r"(?<!\S)(?:[^\w\r\n]*билеты[ \t]*[:—–-]?[ \t]+)?"
    r"(?P<link>https://(?:[a-z0-9-]+\.)?qtickets\.events/\s*[0-9]+"
    r"(?:-\s*[a-z0-9_]+)+/?(?:[?#][^\s<>]*)?)[ \t]*\r?$", re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class TicketInput:
    url: str | None
    spans: list[tuple[int, int]]
    suggested_url: str | None = None


def ticket_input(text: str, entities: list[MessageEntity] | None = None) -> TicketInput:
    links = caption_links(text, entities)
    spans = [span for _, span in links if span is not None]
    # A Telegram URL entity can stop at the domain or in the middle of the slug.
    # Mask all fragments so that a trailing slug is never treated as an artist.
    wrapped = [m for m in _WRAPPED_QTICKETS.finditer(text) if re.search(r"\s", m["link"])]
    if not wrapped:
        return TicketInput(choose_event_url(links), spans)
    spans.extend(m.span() for m in wrapped)
    if len(wrapped) != 1:
        return TicketInput(None, spans)
    match = wrapped[0]
    suggestion = re.sub(r"\s+", "", match["link"])
    hidden = {
        entity.url for entity in entities or () if entity.type == "text_link" and entity.url
        and URL_RE.fullmatch(entity.url) and is_event_source_url(entity.url)
        and match.start("link") <= utf16_offset_to_python_index(text, entity.offset) < match.end("link")
    }
    intact = hidden | {
        url for url, span in links
        if is_event_source_url(url) and (not span or not match.start("link") <= span[0] < match.end("link"))
    }
    if intact:
        # A link behind the broken label is already complete. Competing
        # ticket destinations still require the editor to send just one.
        if len(intact) == 1 and (hidden or suggestion in intact):
            return TicketInput(next(iter(intact)), spans)
        return TicketInput(None, spans)
    if len(suggestion) <= 2048 and is_event_source_url(suggestion):
        return TicketInput(None, spans, suggestion)
    return TicketInput(None, spans)


@dataclass(frozen=True)
class Reschedule:
    previous_date: str
    date: str
    time: str | None = None


_DAY = rf"(?:{WORD_DATE}|{NUMERIC_DATE})"
_MOVE_RE = re.compile(
    rf"(?:(?:с\s+)?(?P<old>{_DAY})\s+)?(?:на|→)\s*(?P<new>{_DAY})"
    rf"(?:[,\s]+(?:в\s+)?(?P<clock>{TIME_RE.pattern}))?", re.IGNORECASE,
)


def parse_reschedule(text: str, current_date: str, previous_date: str | None = None) -> Reschedule | None:
    """One day denotes the old date. Only an explicit destination changes the current session."""
    text = " ".join(text.split())
    if move := _MOVE_RE.fullmatch(text):
        old = move["old"] or previous_date or current_date
        new, clock = move["new"], move["clock"]
    elif DATE_RE.fullmatch(text):
        old, new, clock = text, current_date, None
    else:
        return None
    if not is_calendar_date(old) or not is_calendar_date(new) or same_event_date(old, new):
        return None
    return Reschedule(old, new, clock)


class EventParser:
    def __init__(self, venues: VenueService, default_time: str = "19:00") -> None:
        self._venues = venues
        self._default_time = default_time

    async def parse(
        self, caption: str | None, *, city: str | None = None, entities: list[MessageEntity] | None = None,
    ) -> ParsedCaption:
        raw = caption or ""
        ticket = ticket_input(raw, entities)
        spans = ticket.spans.copy()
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
        address_spans = []
        explicit_addresses = []
        for line in address_lines:
            address = (line["address"] or "").strip()
            start, end = line.span()
            if not address:
                continuation_start = caption_text.find("\n", end) + 1
                if continuation_start:
                    continuation, _, _ = caption_text[continuation_start:].partition("\n")
                    candidate = continuation.strip()
                    if CAPTION_FIELD_RE.match(candidate):
                        candidate = ""
                    elif DATE_RE.match(candidate) and not self._remove_spans(
                        candidate, parse_editor_schedule(candidate).spans,
                    ).strip(" \t,.;:!?…"):
                        candidate = ""
                    if looks_like_address_line(candidate):
                        address = candidate
                        end = continuation_start + len(continuation)
            address_spans.append((start, end))
            explicit_addresses.append(address)
        spans.extend(address_spans)
        caption_text = self._remove_spans(caption_text, address_spans)
        schedule = parse_editor_schedule(caption_text)
        date = schedule.date
        invalid_date = date is not None and not is_calendar_date(date)
        spans.extend(schedule.spans)

        venues = self._venues.for_city(city) if city else self._venues
        venue_result = await venues.find_in_text(self._remove_spans(caption_text, schedule.spans))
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
        address = explicit_addresses[0] if explicit_addresses else None
        address_needs_confirmation = address is not None and (
            not is_local_address(address, city, venue_name=venue_name)
            or any(not same_venue_address(address, other, city) for other in explicit_addresses[1:])
        )

        return ParsedCaption(
            raw_caption=self._remove_spans(raw, ticket.spans).strip() if ticket.suggested_url else raw.strip(),
            artist=artist,
            date=date if not invalid_date else None,
            invalid_date=invalid_date,
            date_needs_confirmation=schedule.needs_date,
            time=schedule.time or self._default_time,
            time_explicit=schedule.time is not None,
            time_needs_confirmation=schedule.needs_time,
            event_url=ticket.url,
            suggested_url=ticket.suggested_url,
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
