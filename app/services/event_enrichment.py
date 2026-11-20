from __future__ import annotations

import re

from app.models import PendingEvent
from app.services.source_events import MONTHS, SourceEvent, address_city_prefix, bare_city
from app.services.venue_service import VenueService, normalize_venue_key


class EventEnrichmentService:
    def __init__(self, venues: VenueService) -> None:
        self._venues = venues

    async def apply(self, pending: PendingEvent, source: SourceEvent) -> PendingEvent:
        applied: list[str] = []
        venues = self._venues.for_city(pending.city)
        updates: dict[str, object] = {
            "source_url": pending.source_url or source.source_url,
            "source_provider": source.provider,
            "source_description": source.description,
            "source_time_needs_confirmation": source.time_needs_confirmation,
            "source_fetched_at": source.fetched_at,
            "age_restriction": source.age_restriction,
        }

        if source.artist and "artist" not in pending.user_fields:
            updates["artist"] = source.artist
            applied.append("artist")
        if source.date and "date" not in pending.user_fields:
            updates["date"] = source.date
            applied.append("date")
        if source.venue_name and "venue" not in pending.user_fields:
            known = await venues.find(source.venue_name)
            if known:
                updates.update(
                    venue_key=known.key,
                    venue_name=known.name,
                    venue_address=known.address,
                    unknown_venue_name=None,
                    venue_save_decided=True,
                )
                applied.extend(["venue_name", "venue_address"])
            else:
                updates.update(
                    venue_key=None,
                    venue_name=source.venue_name,
                    venue_address=source.venue_address,
                    unknown_venue_name=source.venue_name,
                    venue_save_decided=not bool(source.venue_address),
                )
                applied.append("venue_name")
                if source.venue_address:
                    applied.append("venue_address")
        elif (
            source.venue_name
            and source.venue_address
            and pending.unknown_venue_name
            and not pending.venue_address
            and normalize_venue_key(source.venue_name) == normalize_venue_key(pending.unknown_venue_name)
        ):
            updates.update(venue_name=pending.unknown_venue_name, venue_address=source.venue_address, venue_save_decided=False)
            applied.append("venue_address")

        if source.time and "time" not in pending.user_fields:
            venue_name = updates.get("venue_name", pending.venue_name or pending.unknown_venue_name)
            venue_address = updates.get("venue_address", pending.venue_address)
            conflicting_venue = False
            if source.venue_name and "venue" in pending.user_fields:
                known = await venues.find(source.venue_name)
                source_name = known.name if known else source.venue_name
                conflicting_venue = (
                    not isinstance(venue_name, str)
                    or normalize_venue_key(source_name) != normalize_venue_key(venue_name)
                )
            conflicting_address = bool(
                source.venue_address and isinstance(venue_address, str)
                and not same_venue_address(source.venue_address, venue_address, pending.city)
            )
            conflicting_date = bool(
                source.date and pending.date and "date" in pending.user_fields
                and not same_event_date(source.date, pending.date, known_year=source.date_year)
            )
            if conflicting_date or conflicting_venue or conflicting_address:
                updates["source_time_needs_confirmation"] = True
            else:
                updates.update(
                    time=source.time, source_time_venue_name=venue_name,
                    source_time_venue_address=source.venue_address or venue_address,
                    source_time_year=source.date_year,
                )
                applied.append("time")

        if source.description:
            applied.append("description")
        if source.age_restriction:
            applied.append("age_restriction")
        updates["source_fields"] = list(dict.fromkeys([*pending.source_fields, *applied]))
        updates["source_enriched"] = bool(applied)
        updates["source_confirmed"] = False
        return pending.model_copy(update=updates)


def _calendar_parts(date: str) -> tuple[int, int, int | None] | None:
    word_date = re.fullmatch(r"(\d{1,2})\s*([а-я]+)(?:\s+(\d{4}))?", date.casefold())
    if word_date and word_date[2] in MONTHS[1:]:
        return int(word_date[1]), MONTHS.index(word_date[2]), int(word_date[3]) if word_date[3] else None
    numeric = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?", date)
    if numeric:
        year = int(numeric[3]) if numeric[3] else None
        if numeric[3] and len(numeric[3]) == 2:
            year += 2000
        return int(numeric[1]), int(numeric[2]), year
    return None


def same_event_date(first: str, second: str, *, known_year: int | None = None) -> bool:
    left, right = _calendar_parts(first), _calendar_parts(second)
    if not left or not right:
        return first == second
    expected_year = known_year or left[2]
    return left[:2] == right[:2] and (not expected_year or not right[2] or expected_year == right[2])


def same_venue_address(first: str, second: str, city: str) -> bool:
    normalized = []
    city_key = normalize_venue_key(bare_city(city))
    for address in (first, second):
        locality = address_city_prefix(address)
        if locality and normalize_venue_key(bare_city(locality)) == city_key:
            address = address.split(",", 1)[1]
        key = normalize_venue_key(address)
        normalized.append(re.sub(r"^ул(?:ица)?-", "", key))
    return normalized[0] == normalized[1]


def require_local_time(pending: PendingEvent) -> None:
    if "time" in pending.source_fields and "time" not in pending.user_fields:
        pending.source_fields.remove("time")
        pending.source_time_needs_confirmation = True


def source_confirmation_text(pending: PendingEvent) -> str:
    provider = {
        "qtickets": "QTickets",
        "yandex_afisha": "Яндекс Афиша",
        "afisha": "Афиша.ру",
        "ticketscloud": "Ticketscloud",
    }.get(pending.source_provider or "", pending.source_provider or "страница события")
    time_display = pending.time or "—"
    if "time" not in pending.source_fields and "time" not in pending.user_fields:
        time_display = f"{time_display} (по умолчанию)"
    return (
        f"Нашёл данные на {provider}:\n\n"
        f"Артист: {pending.artist or '—'}\n"
        f"Дата: {pending.date or '—'}\n"
        f"Время: {time_display}\n"
        f"Место: {pending.venue_name or pending.unknown_venue_name or '—'}\n"
        f"Адрес: {pending.venue_address or '—'}\n\n"
        "Проверь перед генерацией."
    )
