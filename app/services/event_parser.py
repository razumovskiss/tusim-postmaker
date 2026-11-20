from __future__ import annotations

import re

from aiogram.types import MessageEntity

from app.models import ParsedCaption
from app.services.entities import utf16_offset_to_python_index
from app.services.venue_service import VenueService


URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
TIME_RE = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
MONTHS = "января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"
DATE_RE = re.compile(
    rf"(?<!\d)(?:0?[1-9]|[12]\d|3[01])\s*(?:{MONTHS})(?:\s+\d{{4}})?(?!\w)"
    r"|(?<!\d)(?:0?[1-9]|[12]\d|3[01])[./-](?:0?[1-9]|1[0-2])(?:[./-]\d{2,4})?(?!\d)",
    re.IGNORECASE,
)


def caption_url(text: str, entities: list[MessageEntity] | None = None) -> tuple[str, tuple[int, int]] | None:
    for entity in entities or ():
        if entity.type not in {"url", "text_link"}:
            continue
        start = utf16_offset_to_python_index(text, entity.offset)
        end = utf16_offset_to_python_index(text, entity.offset + entity.length)
        url = entity.url if entity.type == "text_link" else text[start:end]
        if url and URL_RE.fullmatch(url):
            return url, (start, end)
    match = URL_RE.search(text)
    if match:
        line_start = text.rfind("\n", 0, match.start()) + 1
        line_end = text.find("\n", match.end())
        if line_end == -1:
            line_end = len(text)
        if text[line_start:line_end].strip() == match[0]:
            return match[0], match.span()
        return match[0].rstrip(".,!?)"), match.span()
    return None


class EventParser:
    def __init__(self, venues: VenueService, default_time: str = "19:00") -> None:
        self._venues = venues
        self._default_time = default_time

    async def parse(
        self, caption: str | None, *, city: str | None = None, entities: list[MessageEntity] | None = None,
    ) -> ParsedCaption:
        raw = caption or ""
        spans: list[tuple[int, int]] = []
        link = caption_url(raw, entities)
        if link:
            start, end = link[1]
            line_start = raw.rfind("\n", 0, start) + 1
            line_end = raw.find("\n", end)
            if line_end == -1:
                line_end = len(raw)
            outside_link = raw[line_start:start] + raw[end:line_end]
            if not any(char.isalnum() for char in outside_link):
                start, end = line_start, line_end
            spans.append((start, end))
        # A ticket link can itself contain dates, times and venue aliases.
        caption_text = self._remove_spans(raw, spans)
        date_match = DATE_RE.search(caption_text)
        time_match = TIME_RE.search(caption_text)
        for match in (date_match, time_match):
            if match:
                spans.append(match.span())

        venues = self._venues.for_city(city) if city else self._venues
        venue_result = await venues.find_in_text(caption_text)
        venue = None
        if venue_result:
            venue, venue_span = venue_result
            spans.append(venue_span)

        stripped = self._remove_spans(raw, spans)
        lines = [re.sub(r"\s+", " ", line).strip(" ,;|-–") for line in stripped.splitlines()]
        lines = [line for line in lines if line]
        artist: str | None = None
        unknown_venue_name: str | None = None
        if venue:
            artist = " ".join(lines) or None
        elif len(lines) >= 2:
            artist, unknown_venue_name = " ".join(lines[:-1]) or None, lines[-1]
        elif lines:
            artist = lines[0]

        return ParsedCaption(
            raw_caption=raw.strip(),
            artist=artist,
            date=date_match.group(0).strip() if date_match else None,
            time=time_match.group(0) if time_match else self._default_time,
            time_explicit=time_match is not None,
            event_url=link[0] if link else None,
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
