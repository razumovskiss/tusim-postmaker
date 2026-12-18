from __future__ import annotations

import json
import re
from pathlib import Path

from app.db.database import Database
from app.models import DEFAULT_CITY, Venue
from app.services.event_address import normalize_venue_key, same_venue_address


class VenueService:
    def __init__(self, database: Database, seed_path: Path, city: str = DEFAULT_CITY) -> None:
        self._database = database
        self._seed_path = seed_path
        self.city = city

    def for_city(self, city: str) -> VenueService:
        return VenueService(self._database, self._seed_path, city)

    async def initialize(self) -> None:
        with self._seed_path.open(encoding="utf-8") as file:
            seed_data = json.load(file)
        await self._database.seed_venues([Venue(key=key, **value) for key, value in seed_data.items()])
        # INSERT OR IGNORE does not refresh installations seeded before the
        # editorial correction. Also fix stored drafts used by regeneration.
        if "med" in seed_data:
            await self._database.rename_venue("med", "Мёд", seed_data["med"]["name"])

    async def list_venues(self) -> list[Venue]:
        return await self._database.list_city_venues(self.city)

    async def find(self, value: str, *, address: str | None = None) -> Venue | None:
        needle = normalize_venue_key(value)
        matches = [
            venue for venue in await self.list_venues()
            if any(normalize_venue_key(candidate) == needle for candidate in [venue.key, venue.name, *venue.aliases])
        ]
        if len(matches) == 1:
            return matches[0]
        return next((venue for venue in matches if address and same_venue_address(venue.address, address, self.city)), None)

    async def find_in_text(self, text: str) -> tuple[Venue | None, tuple[int, int]] | None:
        candidates: list[tuple[int, Venue, tuple[int, int]]] = []
        for venue in await self.list_venues():
            for alias in [venue.name, *venue.aliases]:
                pattern = r"[^\S\r\n]+".join(re.escape(part) for part in re.split(r"[ \t]+", alias))
                # Short names at the start of another hall's name ("КСК Олимп")
                # must not silently supply the address of the known venue.
                if alias.casefold() in {"кск", "ksk", "кроп", "krop"}:
                    pattern += r"(?![ \t«“\"'–—-]*\w)"
                match = re.search(rf"(?<!\w){pattern}(?!\w)", text, re.IGNORECASE)
                if match:
                    candidates.append((len(match[0]), venue, match.span()))
        if not candidates:
            return None
        _, venue, span = max(candidates, key=lambda candidate: candidate[0])
        return (None if any(other_span == span and other.key != venue.key for _, other, other_span in candidates)
                else venue), span

    async def add_custom_venue(self, name: str, address: str) -> Venue:
        name_key = normalize_venue_key(name)
        base_key = name_key or "venue"
        while True:
            venues = await self.list_venues()
            for existing in venues:
                if normalize_venue_key(existing.name) == name_key and same_venue_address(existing.address, address, self.city):
                    return existing
            occupied = {venue.key for venue in venues}
            key, suffix = base_key, 1
            while key in occupied:
                suffix += 1
                key = f"{base_key}-{suffix}"
            venue = Venue(key=key, name=name.strip(), address=address.strip(), aliases=[name.strip()])
            if await self._database.insert_city_venue(self.city, venue):
                return venue
            # Another request may have inserted this venue under the same key.
            # Refresh the directory before choosing a different key.
