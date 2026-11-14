from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

from app.db.database import Database
from app.models import Venue


def normalize_venue_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    normalized = re.sub(r"[^\wа-я]+", "-", normalized, flags=re.IGNORECASE)
    return normalized.strip("-")


class VenueService:
    def __init__(self, database: Database, seed_path: Path) -> None:
        self._database = database
        self._seed_path = seed_path
        self._venues: list[Venue] = []

    async def initialize(self) -> None:
        with self._seed_path.open(encoding="utf-8") as file:
            seed_data = json.load(file)
        await self._database.seed_venues([Venue(key=key, **value) for key, value in seed_data.items()])
        # INSERT OR IGNORE does not refresh installations seeded before the
        # editorial correction. Also fix stored drafts used by regeneration.
        if "med" in seed_data:
            await self._database.rename_venue("med", "Мёд", seed_data["med"]["name"])
        await self.reload()

    async def reload(self) -> None:
        self._venues = await self._database.list_venues()

    async def list_venues(self) -> list[Venue]:
        return list(self._venues)

    async def find(self, value: str) -> Venue | None:
        needle = normalize_venue_key(value)
        for venue in self._venues:
            if any(normalize_venue_key(candidate) == needle for candidate in [venue.key, venue.name, *venue.aliases]):
                return venue
        return None

    async def find_in_text(self, text: str) -> tuple[Venue, tuple[int, int]] | None:
        candidates: list[tuple[int, Venue, tuple[int, int]]] = []
        for venue in self._venues:
            for alias in [venue.name, *venue.aliases]:
                match = re.search(rf"(?<![\wа-яё]){re.escape(alias)}(?![\wа-яё])", text, re.IGNORECASE)
                if match:
                    candidates.append((len(alias), venue, match.span()))
        if not candidates:
            return None
        _, venue, span = max(candidates, key=lambda candidate: candidate[0])
        return venue, span

    async def add_custom_venue(self, name: str, address: str) -> Venue:
        base_key = normalize_venue_key(name) or "venue"
        key = base_key
        existing = {venue.key for venue in self._venues}
        suffix = 2
        while key in existing:
            key = f"{base_key}-{suffix}"
            suffix += 1
        venue = Venue(key=key, name=name.strip(), address=address.strip(), aliases=[name.strip()])
        await self._database.add_venue(venue)
        await self.reload()
        return venue
