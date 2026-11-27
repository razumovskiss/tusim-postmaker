import asyncio
from pathlib import Path

import pytest
from aiosqlite import Cursor

from app.models import PendingEvent, Venue
from app.services.venue_service import VenueService


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["кроп", "KROP", "кроп арена"])
async def test_krop_aliases(venue_service, alias):
    venue = await venue_service.find(alias)
    assert venue and venue.name == "Кроп Арена"


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["мёд", "мед", "MED", "клуб «Мёд»"])
async def test_med_aliases(venue_service, alias):
    venue = await venue_service.find(alias)
    assert venue and venue.name == "клуб «Мёд»"


@pytest.mark.asyncio
async def test_existing_med_venue_and_draft_are_migrated(database):
    await database.add_venue(Venue(key="med", name="Мёд", address="Saved address", aliases=["med", "мёд"]))
    draft = await database.create_draft(PendingEvent(
        telegram_user_id=1, telegram_message_id=1, photo_file_id="test", local_image_path="test.jpg",
        artist="Артист", date="21 ноября", time="18:00", venue_key="med", venue_name="Мёд",
        venue_address="Saved address", event_url="https://example.com/event",
    ), description="Описание.", age_restriction=None, extra_info=None, warnings=[])
    seed = Path(__file__).resolve().parents[1] / "config" / "venues.json"
    service = VenueService(database, seed)
    await service.initialize()
    await service.initialize()

    venue = await service.find("med")
    updated = await database.get_draft(draft.id)
    assert venue.name == updated.venue_name == "клуб «Мёд»"
    assert venue.address == updated.venue_address == "Saved address"
    assert updated.time == "18:00"
    assert updated.description == "Описание."


@pytest.mark.asyncio
async def test_migration_preserves_customized_venue_name(database):
    await database.add_venue(Venue(key="med", name="Пользовательское название", address="Address"))
    seed = Path(__file__).resolve().parents[1] / "config" / "venues.json"
    service = VenueService(database, seed)
    await service.initialize()

    assert (await service.find("med")).name == "Пользовательское название"


@pytest.mark.asyncio
async def test_custom_venue_identity_uses_normalized_name_address_and_city(venue_service):
    city = venue_service.for_city("Иркутск")
    first, repeated, different = await asyncio.gather(
        city.add_custom_venue("Зал Ёлка", "ул. Ленина, 1"),
        venue_service.for_city("Иркутск").add_custom_venue("ЗАЛ ЕЛКА", "г. Иркутск, улица Ленина, 1"),
        city.add_custom_venue("Зал Ёлка", "ул. Ленина, 2"),
    )
    other_city = await venue_service.for_city("Томск").add_custom_venue("Зал Ёлка", "Улица, 1")
    assert repeated == first
    assert different.key != first.key
    assert len(await city.list_venues()) == 2
    assert await venue_service.for_city("Томск").list_venues() == [other_city]


@pytest.mark.asyncio
async def test_city_aliases_reuse_default_and_migrate_preexisting_directories(database):
    saved = Venue(key="club", name="Клуб", address="улица Ленина, 1")
    alias = saved.model_copy(update={"address": "улица Ленина, 2"})
    rostov = saved.model_copy(update={"address": "улица Мира, 1"})
    await database.connection.execute("DELETE FROM settings WHERE key='normalized_city_keys'")
    await database.connection.executemany("INSERT OR REPLACE INTO cities VALUES (?,?)", [
        ("иркутск", "Иркутск"), ("г. иркутск", "г. Иркутск"),
    ])
    await database.connection.execute("INSERT INTO editors VALUES (1,'г. Иркутск')")
    await database.connection.executemany("INSERT INTO city_venues VALUES (?,?,?)", [
        ("Иркутск", saved.key, saved.model_dump_json()), ("г. Иркутск", alias.key, alias.model_dump_json()),
        ("г. Ростов-на-Дону", rostov.key, rostov.model_dump_json()),
    ])
    await database.connection.commit()
    await database.initialize()
    await database.initialize()
    assert await database.canonical_city("г. РОСТОВ–НА–ДОНУ") == "Ростов-на-Дону"
    assert await database.list_city_venues("Ростов-на-Дону") == [rostov]
    assert await database.list_city_venues("г. Ростов-на-Дону") == [rostov]
    assert await database.editor_city(1) == "Иркутск"
    venues = await database.list_city_venues("г. ИРКУТСК")
    assert {venue.address for venue in venues} == {saved.address, alias.address}
    assert len({venue.key for venue in venues}) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("already_normalized", [False, True])
async def test_city_migration_merges_equivalent_venues_and_preserves_aliases(database, already_normalized):
    original = Venue(key="moon", name="Клуб Луна", address="ул. Ленина, 7", aliases=["Луна"])
    duplicate = original.model_copy(update={"address": "Ленина, 7", "aliases": ["Moon"]})
    await database.connection.execute("DELETE FROM settings WHERE key='merged_venue_addresses'")
    if already_normalized:
        duplicate.key = "moon-2"
        cities = ("иркутск", "иркутск")
    else:
        await database.connection.execute("DELETE FROM settings WHERE key='normalized_city_keys'")
        cities = ("Иркутск", "г. Иркутск")
    await database.connection.executemany("INSERT INTO city_venues VALUES (?,?,?)", [
        (city, venue.key, venue.model_dump_json()) for city, venue in zip(cities, (original, duplicate))
    ])
    await database.connection.commit()
    await database.initialize()
    await database.initialize()
    saved, = await database.list_city_venues("г. Иркутск")
    assert saved.key == original.key and saved.address == original.address and saved.aliases == ["Луна", "Moon"]
    directory = VenueService(database, Path("unused.json"), "Иркутск")
    assert (await directory.find_in_text("Клуб Луна"))[0] == saved


@pytest.mark.asyncio
@pytest.mark.parametrize("marker_exists", [False, True])
async def test_seed_and_startup_do_not_keep_equivalent_venues_twice(database, marker_exists):
    seed = Path(__file__).resolve().parents[1] / "config" / "venues.json"
    service = VenueService(database, seed)
    await database.add_venue(Venue(key="old-krop", name="Кроп Арена", address="14-я Линия, 84", aliases=["Старая афиша"]))
    await database.add_venue(Venue(key="krop", name="Кроп Арена", address="ул. 14-я Линия, 84", aliases=["krop"]))
    await database.add_venue(Venue(key="other-krop", name="Кроп Арена", address="14-я Линия, 86", aliases=["Другой зал"]))
    if not marker_exists:
        await database.connection.execute("DELETE FROM settings WHERE key='merged_venue_addresses'")
        await database.connection.commit()

    for _ in range(2):
        await database.close()
        await database.connect()
        await database.initialize()
        await service.initialize()
        venues = [venue for venue in await service.list_venues() if venue.name == "Кроп Арена"]
        assert len(venues) == 2
        venue = next(venue for venue in venues if venue.key != "other-krop")
        assert {"Старая афиша", "krop"} <= set(venue.aliases)
        assert (await service.find("Другой зал")).key == "other-krop"


@pytest.mark.asyncio
async def test_concurrent_commit_can_finish_while_city_display_name_is_being_read(database, monkeypatch):
    await database.set_editor(1, "Томск")
    reading = asyncio.Event()
    released = asyncio.Event()
    fetchone = Cursor.fetchone

    async def pause_read(cursor):
        if cursor.description and cursor.description[0][0] == "display_name":
            reading.set()
            await released.wait()
        return await fetchone(cursor)

    monkeypatch.setattr(Cursor, "fetchone", pause_read)
    assigning = asyncio.create_task(database.set_editor(2, "г. Иркутск"))
    try:
        await asyncio.wait_for(reading.wait(), 3)
        await asyncio.wait_for(database.set_editor(1, None), 3)
    finally:
        released.set()
        await assigning
    assert await database.editor_city(1) is None
    assert await database.editor_city(2) == "Иркутск"
