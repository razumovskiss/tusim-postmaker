from __future__ import annotations

from pathlib import Path

import pytest_asyncio

from app.db.database import Database
from app.services.venue_service import VenueService


@pytest_asyncio.fixture
async def venue_service(tmp_path: Path):
    database = Database(tmp_path / "tusim.db")
    await database.connect()
    await database.initialize()
    seed = Path(__file__).resolve().parents[1] / "config" / "venues.json"
    service = VenueService(database, seed)
    await service.initialize()
    yield service
    await database.close()


@pytest_asyncio.fixture
async def database(tmp_path: Path):
    result = Database(tmp_path / "tusim.db")
    await result.connect()
    await result.initialize()
    yield result
    await result.close()
