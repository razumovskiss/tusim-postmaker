from __future__ import annotations

from app.models import PendingEvent
from app.services.event_address import is_complete_address, parse_address, same_venue_address
from app.services.source_events import SourceEvent, same_event_date
from app.services.venue_service import VenueService, normalize_venue_key


class EventEnrichmentService:
    def __init__(self, venues: VenueService) -> None:
        self._venues = venues

    async def apply(self, pending: PendingEvent, source: SourceEvent) -> PendingEvent:
        applied: list[str] = []
        venues = self._venues.for_city(pending.city)
        source_address = source.venue_address
        if source_address and not is_complete_address(parse_address(source_address, venue_name=source.venue_name)):
            source_address = None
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
            explicit_address = pending.venue_address if "venue_address" in pending.user_fields else None
            known = await venues.find(source.venue_name, address=explicit_address or source.venue_address)
            if known and not pending.address_needs_confirmation and (
                not explicit_address or same_venue_address(known.address, explicit_address, pending.city)
            ):
                updates.update(
                    venue_key=known.key,
                    venue_name=known.name,
                    venue_address=explicit_address or known.address,
                    unknown_venue_name=None,
                    venue_save_decided=True,
                )
                applied.append("venue_name")
                if not explicit_address:
                    applied.append("venue_address")
            else:
                address = explicit_address or (None if pending.address_needs_confirmation else source_address)
                updates.update(
                    venue_key=None,
                    venue_name=source.venue_name,
                    venue_address=address,
                    unknown_venue_name=source.venue_name,
                    venue_save_decided=not bool(address),
                )
                applied.append("venue_name")
                if address and not explicit_address:
                    applied.append("venue_address")
        elif (
            source.venue_name
            and source_address
            and pending.unknown_venue_name
            and not pending.venue_address
            and not pending.address_needs_confirmation
            and normalize_venue_key(source.venue_name) == normalize_venue_key(pending.unknown_venue_name)
        ):
            known = await venues.find(pending.unknown_venue_name, address=source_address)
            if known and same_venue_address(known.address, source_address, pending.city):
                updates.update(
                    venue_key=known.key, venue_name=known.name, venue_address=known.address,
                    unknown_venue_name=None, venue_save_decided=True,
                )
            else:
                updates.update(
                    venue_name=pending.unknown_venue_name, venue_address=source_address, venue_save_decided=False,
                )
            applied.append("venue_address")

        if source.time and "time" not in pending.user_fields:
            venue_name = updates.get("venue_name", pending.venue_name or pending.unknown_venue_name)
            venue_address = updates.get("venue_address", pending.venue_address)
            conflicting_venue = False
            if source.venue_name and "venue" in pending.user_fields:
                known = await venues.find(source.venue_name, address=source.venue_address)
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
    intro = f"Нашёл данные на {provider}:" if pending.source_enriched else "Данные для поста"
    date = pending.date or "—"
    if pending.previous_date:
        date = f"{pending.previous_date} → {date}"
    return (
        f"{intro}\n\n"
        f"Артист: {pending.artist or '—'}\n"
        f"Дата: {date}\n"
        f"Время: {time_display}\n"
        f"Место: {pending.venue_name or pending.unknown_venue_name or '—'}\n"
        f"Адрес: {pending.venue_address or '—'}\n"
        + (f"Промокод: {pending.promo_code}\n" if pending.promo_code else "")
        + "\n"
        + (f"{pending.source_notice}\n\n" if pending.source_notice else "")
        + "Проверь перед генерацией."
    )
