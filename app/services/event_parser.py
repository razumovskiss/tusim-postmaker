from __future__ import annotations

import re

from app.models import ParsedCaption
from app.services.venue_service import VenueService


URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
TIME_RE = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
MONTHS = "января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"
DATE_RE = re.compile(
    rf"(?<!\d)(?:0?[1-9]|[12]\d|3[01])\s*(?:{MONTHS})(?:\s+\d{{4}})?(?!\w)"
    r"|(?<!\d)(?:0?[1-9]|[12]\d|3[01])[./-](?:0?[1-9]|1[0-2])(?:[./-]\d{2,4})?(?!\d)",
    re.IGNORECASE,
)


class EventParser:
    def __init__(self, venues: VenueService, default_time: str = "19:00") -> None:
        self._venues = venues
        self._default_time = default_time

    async def parse(self, caption: str | None, *, city: str | None = None) -> ParsedCaption:
        raw = (caption or "").strip()
        spans: list[tuple[int, int]] = []
        url_match = URL_RE.search(raw)
        if url_match:
            spans.append(url_match.span())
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
            raw_caption=raw,
            artist=artist,
            date=date_match.group(0).strip() if date_match else None,
            time=time_match.group(0) if time_match else self._default_time,
            time_explicit=time_match is not None,
            event_url=url_match.group(0).rstrip(".,!?)") if url_match else None,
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
