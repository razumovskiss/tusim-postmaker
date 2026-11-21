import asyncio
from pathlib import Path

import pytest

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
