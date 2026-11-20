from __future__ import annotations

import re

from aiogram.types import MessageEntity

from app.models import ParsedCaption
from app.services.entities import utf16_offset_to_python_index
from app.services.source_events import is_calendar_date, is_event_source_url, is_supported_source_url
from app.services.venue_service import VenueService


URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
LINK_LABEL_RE = re.compile(
    r"(?:купить\s+(?:билет(?:ы)?|билеты\s+здесь)|билет(?:ы)?(?:\s+здесь)?|"
    r"ссылка\s+на\s+билеты|профиль|подробнее|регистрация)", re.IGNORECASE,
)
TICKET_CTA_RE = re.compile(r"(?:купить|заказать|забронировать)\s+билеты?\b", re.IGNORECASE)
TIME_RE = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
MONTHS = "января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"
DATE_RE = re.compile(
    rf"(?<!\d)(?:0?[1-9]|[12]\d|3[01])\s*(?:{MONTHS})(?:\s+\d{{4}})?(?!\w)"
    r"|(?<!\d)(?:0?[1-9]|[12]\d|3[01])[./-](?:0?[1-9]|1[0-2])(?:[./-]\d{2,4})?(?!\d)",
    re.IGNORECASE,
)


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
        date_match = DATE_RE.search(caption_text)
        date = date_match.group(0).strip() if date_match else None
        invalid_date = date is not None and not is_calendar_date(date)
        time_match = TIME_RE.search(caption_text)
        for match in (date_match, time_match):
            if match:
                spans.append(match.span())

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
        lines = [re.sub(r"\s+", " ", line).strip(" ,;|-–") for line in stripped.splitlines()]
        lines = [line for line in lines if line]
        artist: str | None = None
        if venue or unknown_venue_name:
            artist = " ".join(lines) or None
        elif len(lines) >= 2:
            artist, unknown_venue_name = " ".join(lines[:-1]) or None, lines[-1]
        elif lines:
            artist = lines[0]

        return ParsedCaption(
            raw_caption=raw.strip(),
            artist=artist,
            date=date if not invalid_date else None,
            invalid_date=invalid_date,
            time=time_match.group(0) if time_match else self._default_time,
            time_explicit=time_match is not None,
            event_url=choose_event_url(links),
            venue=venue,
            unknown_venue_name=unknown_venue_name,
        )

    @staticmethod
    def _remove_spans(text: str, spans: list[tuple[int, int]]) -> str:
        result = list(text)
        for start, end in spans:
            for index in range(start, end):
                result[index] = " "
        return "".join(result)
