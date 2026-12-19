from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from weakref import WeakValueDictionary

import aiosqlite

from app.models import DEFAULT_CITY, DraftStatus, EventDraft, PendingEvent, PreparedPreview, TemplateData, Venue, VerificationCleanup
from app.services.event_address import city_display_name, city_key, normalize_venue_key, same_venue_address


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Database:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._connection: aiosqlite.Connection | None = None
        self._draft_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def draft_lock(self, draft_id: str) -> asyncio.Lock:
        lock = self._draft_locks.get(draft_id)
        if lock is None:
            lock = asyncio.Lock()
            self._draft_locks[draft_id] = lock
        return lock

    async def connect(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = await aiosqlite.connect(self._path)
        self._connection.row_factory = aiosqlite.Row

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    @property
    def connection(self) -> aiosqlite.Connection:
        if self._connection is None:
            raise RuntimeError("Database is not connected")
        return self._connection

    async def initialize(self) -> None:
        await self.connection.executescript(
            """
            PRAGMA foreign_keys = ON;
            PRAGMA secure_delete = ON;
            CREATE TABLE IF NOT EXISTS luna_usage (
                bot_id INTEGER NOT NULL, day INTEGER NOT NULL, used INTEGER NOT NULL,
                PRIMARY KEY(bot_id,day)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS first_messages (
                bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                PRIMARY KEY(bot_id,chat_id,user_id,message_id)
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS drafts (
                id TEXT PRIMARY KEY, telegram_user_id INTEGER NOT NULL,
                telegram_message_id INTEGER, artist TEXT NOT NULL,
                date_display TEXT NOT NULL, time_display TEXT NOT NULL,
                previous_date TEXT, promo_code TEXT,
                venue_key TEXT, venue_name TEXT NOT NULL, venue_address TEXT NOT NULL,
                event_url TEXT NOT NULL, source_url TEXT, source_provider TEXT,
                source_description TEXT, source_fetched_at TEXT,
                source_fields_json TEXT NOT NULL DEFAULT '[]', description TEXT NOT NULL,
                age_restriction TEXT, extra_info TEXT,
                agent_warnings_json TEXT NOT NULL DEFAULT '[]',
                image_file_id TEXT NOT NULL, local_image_path TEXT NOT NULL,
                status TEXT NOT NULL, caption_text TEXT,
                verified_message_id INTEGER, verification_caption_text TEXT,
                edit_prompt_message_id INTEGER, verification_cleanup_json TEXT,
                pending_preview_json TEXT, template_json TEXT, generation_request_json TEXT,
                preview_captions_json TEXT NOT NULL DEFAULT '{}',
                unconfirmed_preview_edits_json TEXT NOT NULL DEFAULT '{}',
                workflow_message_ids_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS venues (
                key TEXT PRIMARY KEY, name TEXT NOT NULL, address TEXT NOT NULL,
                aliases_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS editors (
                user_id INTEGER PRIMARY KEY, city TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ban_moderators (
                grant_id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                UNIQUE(chat_id, bot_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS ban_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL, source_date INTEGER NOT NULL,
                display_name TEXT NOT NULL, created_at INTEGER NOT NULL,
                state TEXT NOT NULL, superseded INTEGER NOT NULL DEFAULT 0,
                reviewer_id INTEGER, reviewed_at INTEGER,
                UNIQUE(chat_id, bot_id, user_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS ban_history_queue ON ban_history(chat_id, state, id);
            CREATE TABLE IF NOT EXISTS spam_samples (
                bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
                body TEXT NOT NULL, label TEXT NOT NULL CHECK(label IN ('spam', 'ham')),
                expires_at INTEGER NOT NULL,
                PRIMARY KEY(bot_id, chat_id, body)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS spam_samples_expiry ON spam_samples(expires_at);
            CREATE TABLE IF NOT EXISTS cities (
                normalized_name TEXT PRIMARY KEY, display_name TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS request_prompts (
                user_id INTEGER NOT NULL, message_id INTEGER NOT NULL, request_id INTEGER NOT NULL,
                PRIMARY KEY(user_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS city_venues (
                city TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(city, key)
            );
            CREATE TABLE IF NOT EXISTS templates (
                id INTEGER PRIMARY KEY CHECK (id = 1), json_data TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        columns = {row[1] for row in await (await self.connection.execute("PRAGMA table_info(drafts)")).fetchall()}
        migrations = {
            "previous_date": "ALTER TABLE drafts ADD COLUMN previous_date TEXT",
            "promo_code": "ALTER TABLE drafts ADD COLUMN promo_code TEXT",
            "city": "ALTER TABLE drafts ADD COLUMN city TEXT NOT NULL DEFAULT 'Ростов-на-Дону'",
            "source_provider": "ALTER TABLE drafts ADD COLUMN source_provider TEXT",
            "source_description": "ALTER TABLE drafts ADD COLUMN source_description TEXT",
            "source_fetched_at": "ALTER TABLE drafts ADD COLUMN source_fetched_at TEXT",
            "source_fields_json": "ALTER TABLE drafts ADD COLUMN source_fields_json TEXT NOT NULL DEFAULT '[]'",
            "workflow_message_ids_json": "ALTER TABLE drafts ADD COLUMN workflow_message_ids_json TEXT NOT NULL DEFAULT '[]'",
            "verified_message_id": "ALTER TABLE drafts ADD COLUMN verified_message_id INTEGER",
            "verification_caption_text": "ALTER TABLE drafts ADD COLUMN verification_caption_text TEXT",
            "edit_prompt_message_id": "ALTER TABLE drafts ADD COLUMN edit_prompt_message_id INTEGER",
            "verification_cleanup_json": "ALTER TABLE drafts ADD COLUMN verification_cleanup_json TEXT",
            "pending_preview_json": "ALTER TABLE drafts ADD COLUMN pending_preview_json TEXT",
            "template_json": "ALTER TABLE drafts ADD COLUMN template_json TEXT",
            "generation_request_json": "ALTER TABLE drafts ADD COLUMN generation_request_json TEXT",
            "preview_captions_json": "ALTER TABLE drafts ADD COLUMN preview_captions_json TEXT NOT NULL DEFAULT '{}'",
            "unconfirmed_preview_edits_json": "ALTER TABLE drafts ADD COLUMN unconfirmed_preview_edits_json TEXT NOT NULL DEFAULT '{}'",
        }
        for name, statement in migrations.items():
            if name not in columns:
                await self.connection.execute(statement)
        await self.connection.execute(
            """UPDATE drafts
            SET workflow_message_ids_json='[' || telegram_message_id || ']'
            WHERE workflow_message_ids_json='[]' AND telegram_message_id IS NOT NULL"""
        )
        await self._migrate_legacy_previews(columns)
        await self._migrate_city_keys()
        await self._merge_duplicate_venue_addresses()
        if "age_restriction" in columns:
            await self.connection.execute(
                """UPDATE drafts SET age_restriction=NULL WHERE age_restriction IS NOT NULL
                AND NOT EXISTS(SELECT 1 FROM json_each(source_fields_json) WHERE value='age_restriction')
                AND NOT EXISTS(SELECT 1 FROM settings WHERE key='confirmed_age_migration')""",
            )
            await self.connection.execute("INSERT OR IGNORE INTO settings (key,value) VALUES ('confirmed_age_migration','1')")
        if "status" in columns:
            await self.connection.execute(
                "UPDATE drafts SET status=? WHERE status=? AND generation_request_json IS NOT NULL",
                (DraftStatus.PENDING_GENERATION.value, DraftStatus.CREATING.value),
            )
        await self.connection.commit()

    async def _migrate_legacy_previews(self, columns: set[str]) -> None:
        legacy = await (await self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='draft_messages'",
        )).fetchone()
        if not legacy and "final_message_id" not in columns:
            return
        migrated = await (await self.connection.execute(
            "SELECT 1 FROM settings WHERE key='root_preview_migration'",
        )).fetchone()
        if migrated:
            return
        if legacy:
            await self.connection.execute(
                """UPDATE drafts SET workflow_message_ids_json=(SELECT json_group_array(value) FROM (
                    SELECT value FROM json_each(drafts.workflow_message_ids_json)
                    UNION SELECT message_id AS value FROM draft_messages WHERE draft_id=drafts.id
                )) WHERE EXISTS (SELECT 1 FROM draft_messages WHERE draft_id=drafts.id)"""
            )
        if "final_message_id" in columns:
            await self.connection.execute(
                """UPDATE drafts SET verified_message_id=COALESCE(verified_message_id, final_message_id),
                    status=CASE WHEN status='FINALIZING' THEN 'READY' ELSE status END
                    WHERE final_message_id IS NOT NULL OR status='FINALIZING'"""
            )
        for name in ("preview_message_id", "final_message_id"):
            if name in columns:
                await self.connection.execute(
                    f"""UPDATE drafts SET workflow_message_ids_json=json_insert(workflow_message_ids_json, '$[#]', {name})
                    WHERE {name} IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM json_each(drafts.workflow_message_ids_json) WHERE value=drafts.{name}
                    )"""
                )
        await self.connection.execute("INSERT INTO settings (key,value) VALUES ('root_preview_migration','1')")

    async def _migrate_city_keys(self) -> None:
        marker = "normalized_city_keys"
        cursor = await self.connection.execute("SELECT 1 FROM settings WHERE key=?", (marker,))
        if await cursor.fetchone():
            return
        names = await (await self.connection.execute("SELECT display_name FROM cities ORDER BY rowid")).fetchall()
        editors = await self.list_editors()
        rows = await (await self.connection.execute("SELECT city,payload FROM city_venues ORDER BY rowid")).fetchall()
        display_names = {city_key(DEFAULT_CITY): DEFAULT_CITY}
        for name in [*(row[0] for row in names), *(city for _, city in editors), *(row[0] for row in rows)]:
            display_names.setdefault(city_key(name), city_display_name(name))
        await self.connection.execute("DELETE FROM cities")
        await self.connection.executemany("INSERT INTO cities VALUES (?,?)", display_names.items())
        await self.connection.executemany("UPDATE editors SET city=? WHERE user_id=?", (
            (display_names[city_key(city)], user_id) for user_id, city in editors
        ))
        await self.connection.execute("DELETE FROM city_venues")
        seen: dict[str, set[str]] = {}
        for row in rows:
            key = city_key(row["city"])
            if row["payload"] in seen.setdefault(key, set()):
                continue
            seen[key].add(row["payload"])
            venue = Venue.model_validate_json(row["payload"])
            base_key = venue.key
            suffix = 1
            while not await self._insert_city_venue(key, venue):
                suffix += 1
                venue = venue.model_copy(update={"key": f"{base_key}-{suffix}"})
        await self.connection.execute("INSERT INTO settings (key,value) VALUES (?,'1')", (marker,))

    async def _merge_duplicate_venue_addresses(self) -> None:
        marker = "merged_venue_addresses"
        cursor = await self.connection.execute("SELECT 1 FROM settings WHERE key=?", (marker,))
        if await cursor.fetchone():
            return
        default_key = city_key(DEFAULT_CITY)
        rows = await (await self.connection.execute("SELECT city,payload FROM city_venues ORDER BY rowid")).fetchall()
        directories = {default_key: await self.list_venues()}
        for row in rows:
            directories.setdefault(row["city"], []).append(Venue.model_validate_json(row["payload"]))
        for city, venues in directories.items():
            by_name: dict[str, list[Venue]] = {}
            for venue in venues:
                namesakes = by_name.setdefault(normalize_venue_key(venue.name), [])
                match = next((saved for saved in namesakes if same_venue_address(saved.address, venue.address, city)), None)
                if match is None:
                    namesakes.append(venue)
                    continue
                match.aliases = list(dict.fromkeys([*match.aliases, *venue.aliases]))
                if city == default_key:
                    await self.connection.execute("UPDATE venues SET aliases_json=? WHERE key=?", (json.dumps(match.aliases), match.key))
                    await self.connection.execute("DELETE FROM venues WHERE key=?", (venue.key,))
                else:
                    await self.connection.execute(
                        "UPDATE city_venues SET payload=? WHERE city=? AND key=?", (match.model_dump_json(), city, match.key),
                    )
                    await self.connection.execute("DELETE FROM city_venues WHERE city=? AND key=?", (city, venue.key))
        await self.connection.execute("INSERT INTO settings (key,value) VALUES (?,'1')", (marker,))

    async def editor_city(self, user_id: int) -> str | None:
        async with self.connection.execute("SELECT city FROM editors WHERE user_id=?", (user_id,)) as cursor:
            row = await cursor.fetchone()
        return row["city"] if row else None

    async def canonical_city(self, name: str) -> str:
        key = city_key(name)
        if key == city_key(DEFAULT_CITY):
            return DEFAULT_CITY
        await self.connection.execute("INSERT OR IGNORE INTO cities VALUES (?,?)", (key, city_display_name(name)))
        async with self.connection.execute("SELECT display_name FROM cities WHERE normalized_name=?", (key,)) as cursor:
            row = await cursor.fetchone()
        await self.connection.commit()
        return row["display_name"]

    async def set_editor(self, user_id: int, city: str | None) -> None:
        if city is None:
            await self.connection.execute("DELETE FROM editors WHERE user_id=?", (user_id,))
        else:
            city = await self.canonical_city(city)
            await self.connection.execute(
                "INSERT INTO editors VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET city=excluded.city",
                (user_id, city),
            )
        await self.connection.commit()

    async def list_editors(self) -> list[tuple[int, str]]:
        async with self.connection.execute("SELECT user_id,city FROM editors ORDER BY user_id") as cursor:
            return [(row["user_id"], row["city"]) for row in await cursor.fetchall()]

    async def remember_prompt(self, user_id: int, message_id: int, request_id: int) -> None:
        await self.connection.execute(
            "INSERT OR REPLACE INTO request_prompts VALUES (?,?,?)", (user_id, message_id, request_id)
        )
        await self.connection.commit()

    async def request_for_prompt(self, user_id: int, message_id: int) -> int | None:
        async with self.connection.execute(
            "SELECT request_id FROM request_prompts WHERE user_id=? AND message_id=?", (user_id, message_id)
        ) as cursor:
            row = await cursor.fetchone()
        return row["request_id"] if row else None

    async def open_request_ids(self, user_id: int) -> list[int]:
        async with self.connection.execute(
            "SELECT DISTINCT request_id FROM request_prompts WHERE user_id=?", (user_id,),
        ) as cursor:
            return [row["request_id"] for row in await cursor.fetchall()]

    async def forget_request_prompts(self, user_id: int, request_id: int) -> None:
        await self.connection.execute(
            "DELETE FROM request_prompts WHERE user_id=? AND request_id=?", (user_id, request_id)
        )
        await self.connection.commit()

    async def clear_request_prompts(self) -> None:
        await self.connection.execute("DELETE FROM request_prompts")
        await self.connection.commit()

    async def list_city_venues(self, city: str) -> list[Venue]:
        key = city_key(city)
        if key == city_key(DEFAULT_CITY):
            return await self.list_venues()
        async with self.connection.execute(
            "SELECT payload FROM city_venues WHERE city=? ORDER BY key", (key,)
        ) as cursor:
            return [Venue.model_validate_json(row["payload"]) for row in await cursor.fetchall()]

    async def insert_city_venue(self, city: str, venue: Venue) -> bool:
        inserted = await self._insert_city_venue(city_key(city), venue)
        await self.connection.commit()
        return inserted

    async def _insert_city_venue(self, key: str, venue: Venue) -> bool:
        params = (key, venue.key, venue.model_dump_json())
        sql = "INSERT OR IGNORE INTO city_venues VALUES (?,?,?)"
        if key == city_key(DEFAULT_CITY):
            now = _now().isoformat()
            sql = "INSERT OR IGNORE INTO venues VALUES (?,?,?,?,?,?)"
            params = (venue.key, venue.name, venue.address, json.dumps(venue.aliases), now, now)
        async with self.connection.execute(sql, params) as cursor:
            return cursor.rowcount == 1

    async def seed_venues(self, venues: list[Venue]) -> None:
        saved = {venue.key: venue for venue in await self.list_venues()}
        now = _now().isoformat()
        for venue in venues:
            same_key = saved.get(venue.key)
            equivalents = [existing for existing in saved.values()
                           if normalize_venue_key(existing.name) == normalize_venue_key(venue.name)
                           and same_venue_address(existing.address, venue.address, DEFAULT_CITY)]
            if equivalents and (same_key is None or same_key in equivalents):
                keeper = same_key or equivalents[0]
                aliases = list(dict.fromkeys([*keeper.aliases, *venue.aliases, *(
                    alias for existing in equivalents for alias in existing.aliases
                )]))
                if aliases != keeper.aliases:
                    await self.connection.execute("UPDATE venues SET aliases_json=?,updated_at=? WHERE key=?",
                                                  (json.dumps(aliases), now, keeper.key))
                    keeper.aliases = aliases
                for existing in equivalents:
                    if existing.key != keeper.key:
                        await self.connection.execute("DELETE FROM venues WHERE key=?", (existing.key,))
                        del saved[existing.key]
                continue
            if same_key is not None:
                continue
            await self.connection.execute(
                "INSERT OR IGNORE INTO venues (key,name,address,aliases_json,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                (venue.key, venue.name, venue.address, json.dumps(venue.aliases), now, now),
            )
            saved[venue.key] = venue
        await self.connection.commit()

    async def rename_venue(self, key: str, old_name: str, new_name: str) -> None:
        """Correct a legacy name without overwriting customized venue names."""
        now = _now().isoformat()
        await self.connection.execute(
            "UPDATE venues SET name=?,updated_at=? WHERE key=? AND name=?",
            (new_name, now, key, old_name),
        )
        await self.connection.execute(
            "UPDATE drafts SET venue_name=?,updated_at=? WHERE venue_key=? AND venue_name=? AND city=?",
            (new_name, now, key, old_name, DEFAULT_CITY),
        )
        await self.connection.commit()

    async def list_venues(self) -> list[Venue]:
        cursor = await self.connection.execute(
            "SELECT key,name,address,aliases_json FROM venues ORDER BY name COLLATE NOCASE"
        )
        rows = await cursor.fetchall()
        return [Venue(key=row["key"], name=row["name"], address=row["address"], aliases=json.loads(row["aliases_json"])) for row in rows]

    async def add_venue(self, venue: Venue) -> None:
        now = _now().isoformat()
        await self.connection.execute(
            """INSERT INTO venues (key,name,address,aliases_json,created_at,updated_at) VALUES (?,?,?,?,?,?)
            ON CONFLICT(key) DO UPDATE SET name=excluded.name,address=excluded.address,
            aliases_json=excluded.aliases_json,updated_at=excluded.updated_at""",
            (venue.key, venue.name, venue.address, json.dumps(venue.aliases), now, now),
        )
        await self.connection.commit()

    async def save_template(self, template: TemplateData) -> None:
        await self.connection.execute(
            """INSERT INTO templates (id,json_data,updated_at) VALUES (1,?,?)
            ON CONFLICT(id) DO UPDATE SET json_data=excluded.json_data,updated_at=excluded.updated_at""",
            (template.model_dump_json(), _now().isoformat()),
        )
        await self.connection.commit()

    async def get_template(self) -> TemplateData | None:
        row = await (await self.connection.execute("SELECT json_data FROM templates WHERE id=1")).fetchone()
        return TemplateData.model_validate_json(row["json_data"]) if row else None

    async def create_draft(
        self, pending: PendingEvent, *, description: str, age_restriction: str | None, extra_info: str | None,
        warnings: list[str], generation_template: TemplateData | None = None,
    ) -> EventDraft:
        if not pending.is_ready():
            raise ValueError("Cannot persist an incomplete event")
        now = _now()
        draft = EventDraft(
            id=str(uuid.uuid4()), telegram_user_id=pending.telegram_user_id,
            telegram_message_id=pending.telegram_message_id, city=pending.city, artist=pending.artist or "",
            date=pending.date or "", time=pending.time, venue_key=pending.venue_key,
            previous_date=pending.previous_date, promo_code=pending.promo_code,
            venue_name=pending.venue_name or "", venue_address=pending.venue_address or "",
            event_url=pending.event_url or "", source_url=pending.source_url,
            source_provider=pending.source_provider, source_description=pending.source_description,
            source_fetched_at=pending.source_fetched_at, source_fields=pending.source_fields,
            description=description, age_restriction=pending.age_restriction or age_restriction, extra_info=extra_info,
            agent_warnings=warnings, image_file_id=pending.photo_file_id,
            local_image_path=pending.local_image_path,
            generation_request=pending if generation_template is not None else None,
            template=generation_template,
            workflow_message_ids=pending.workflow_message_ids or [pending.telegram_message_id],
            created_at=now, updated_at=now,
        )
        await self.connection.execute(
            """INSERT INTO drafts (
                id, telegram_user_id, telegram_message_id, city, artist, date_display, time_display,
                previous_date, promo_code, venue_key, venue_name, venue_address, event_url, source_url,
                source_provider, source_description, source_fetched_at, source_fields_json, description,
                age_restriction, extra_info, agent_warnings_json, image_file_id, local_image_path,
                status, workflow_message_ids_json, created_at, updated_at, generation_request_json, template_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (draft.id, draft.telegram_user_id, draft.telegram_message_id, draft.city, draft.artist, draft.date, draft.time,
             draft.previous_date, draft.promo_code, draft.venue_key, draft.venue_name, draft.venue_address,
             draft.event_url, draft.source_url, draft.source_provider, draft.source_description,
             draft.source_fetched_at.isoformat() if draft.source_fetched_at else None,
             json.dumps(draft.source_fields, ensure_ascii=False), draft.description, draft.age_restriction,
             draft.extra_info, json.dumps(draft.agent_warnings, ensure_ascii=False), draft.image_file_id,
             draft.local_image_path, draft.status.value, json.dumps(draft.workflow_message_ids),
             draft.created_at.isoformat(), draft.updated_at.isoformat(),
             pending.model_dump_json() if generation_template is not None else None,
             generation_template.model_dump_json() if generation_template is not None else None),
        )
        await self.connection.commit()
        return draft

    async def get_draft(self, draft_id: str) -> EventDraft | None:
        row = await (await self.connection.execute("SELECT * FROM drafts WHERE id=?", (draft_id,))).fetchone()
        if row is None:
            return None
        cleanup = row["verification_cleanup_json"]
        preview = row["pending_preview_json"]
        template = row["template_json"]
        request = row["generation_request_json"]
        return EventDraft(
            verified_message_id=row["verified_message_id"],
            verification_caption_text=row["verification_caption_text"],
            verification_cleanup=VerificationCleanup.model_validate_json(cleanup) if cleanup else None,
            unconfirmed_preview_edits=json.loads(row["unconfirmed_preview_edits_json"]),
            pending_preview=PreparedPreview.model_validate_json(preview) if preview else None,
            generation_request=PendingEvent.model_validate_json(request) if request else None,
            previous_date=row["previous_date"], promo_code=row["promo_code"],
            template=TemplateData.model_validate_json(template) if template else None,
            id=row["id"], telegram_user_id=row["telegram_user_id"], telegram_message_id=row["telegram_message_id"], city=row["city"], artist=row["artist"], date=row["date_display"], time=row["time_display"], venue_key=row["venue_key"], venue_name=row["venue_name"], venue_address=row["venue_address"], event_url=row["event_url"], source_url=row["source_url"], source_provider=row["source_provider"], source_description=row["source_description"], source_fetched_at=datetime.fromisoformat(row["source_fetched_at"]) if row["source_fetched_at"] else None, source_fields=json.loads(row["source_fields_json"] or "[]"), description=row["description"], age_restriction=row["age_restriction"], extra_info=row["extra_info"], agent_warnings=json.loads(row["agent_warnings_json"]), image_file_id=row["image_file_id"], local_image_path=row["local_image_path"], status=DraftStatus(row["status"]), caption_text=row["caption_text"], workflow_message_ids=json.loads(row["workflow_message_ids_json"] or "[]"), created_at=datetime.fromisoformat(row["created_at"]), updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    async def remember_draft_edit_prompt(self, draft_id: str, message_id: int) -> None:
        await self.connection.execute(
            "UPDATE drafts SET edit_prompt_message_id=? WHERE id=?",
            (message_id, draft_id),
        )
        await self.connection.commit()

    async def cancel_draft_edit_prompt(self, draft_id: str, user_id: int, message_id: int) -> bool:
        """Close the current invitation under the caller's draft lock, keeping any prepared preview."""
        async with self.connection.execute(
            """UPDATE drafts SET edit_prompt_message_id=NULL
            WHERE id=? AND telegram_user_id=? AND edit_prompt_message_id=?
            AND verified_message_id IS NULL AND status NOT IN (?,?)""",
            (draft_id, user_id, message_id, DraftStatus.VERIFIED.value, DraftStatus.DELETING.value),
        ) as cursor:
            cancelled = cursor.rowcount == 1
        await self.connection.commit()
        return cancelled

    async def draft_edit_prompts(self, user_id: int, *, photo: bool) -> list[tuple[int, int, str, str]]:
        async with self.connection.execute(
            """SELECT COALESCE(telegram_message_id, edit_prompt_message_id) AS sort_id,
                      edit_prompt_message_id, artist, date_display
            FROM drafts WHERE telegram_user_id=? AND edit_prompt_message_id IS NOT NULL
            AND verified_message_id IS NULL AND status NOT IN (?,?)
            AND COALESCE(json_extract(pending_preview_json, '$.needs_photo'), 0)=?""",
            (user_id, DraftStatus.VERIFIED.value, DraftStatus.DELETING.value, photo),
        ) as cursor:
            return [(row["sort_id"], row["edit_prompt_message_id"], row["artist"], row["date_display"])
                    for row in await cursor.fetchall()]

    async def draft_for_edit_prompt(self, user_id: int, message_id: int, *, photo: bool = False) -> str | None:
        async with self.connection.execute(
            """SELECT id FROM drafts WHERE telegram_user_id=? AND edit_prompt_message_id=?
            AND COALESCE(json_extract(pending_preview_json, '$.needs_photo'), 0)=?""",
            (user_id, message_id, photo),
        ) as cursor:
            row = await cursor.fetchone()
            return row["id"] if row else None

    async def claim_verified_preview(self, draft_id: str, message_id: int, caption: str | None = None) -> EventDraft | None:
        # The first recorded selection survives cleanup failures and restarts.
        path = f'$."{message_id}"'
        await self.connection.execute(
            """UPDATE drafts SET verified_message_id=?,
            verification_caption_text=COALESCE(
                CASE WHEN json_type(unconfirmed_preview_edits_json, ?) IS NOT NULL THEN ? END,
                json_extract(preview_captions_json, ?), ?
            ),
            edit_prompt_message_id=NULL, updated_at=?
            WHERE id=? AND verified_message_id IS NULL AND status NOT IN (?,?,?,?)""",
            (message_id, path, caption, path, caption, _now().isoformat(), draft_id,
             DraftStatus.VERIFIED.value, DraftStatus.PENDING_DELIVERY.value,
             DraftStatus.PENDING_GENERATION.value, DraftStatus.DELETING.value),
        )
        await self.connection.commit()
        return await self.get_draft(draft_id)

    async def append_draft_message(self, draft_id: str, message_id: int) -> None:
        await self.connection.execute(
            """UPDATE drafts SET workflow_message_ids_json=json_insert(workflow_message_ids_json, '$[#]', ?),
            verification_cleanup_json=CASE
                WHEN verification_cleanup_json IS NOT NULL AND (status=? OR (status<>? AND verified_message_id<>?))
                THEN json_insert(verification_cleanup_json, '$.remaining_message_ids[#]', ?)
                ELSE verification_cleanup_json END,
            updated_at=? WHERE id=? AND NOT EXISTS(
                SELECT 1 FROM json_each(drafts.workflow_message_ids_json) WHERE value=?
            )""",
            (message_id, DraftStatus.DELETING.value, DraftStatus.VERIFIED.value, message_id,
             message_id, _now().isoformat(), draft_id, message_id),
        )
        await self.connection.commit()

    async def save_verification_cleanup(self, draft_id: str, progress: VerificationCleanup) -> None:
        await self.connection.execute(
            "UPDATE drafts SET verification_cleanup_json=? WHERE id=?",
            (progress.model_dump_json(), draft_id),
        )
        await self.connection.commit()

    async def release_verified_preview(self, draft_id: str, message_id: int) -> None:
        await self.connection.execute(
            """UPDATE drafts SET verified_message_id=NULL, verification_caption_text=NULL,
            verification_cleanup_json=NULL, updated_at=?
            WHERE id=? AND verified_message_id=? AND status<>?""",
            (_now().isoformat(), draft_id, message_id, DraftStatus.VERIFIED.value),
        )
        await self.connection.commit()

    async def finish_draft_verification(self, draft_id: str) -> None:
        await self.connection.execute(
            """UPDATE drafts SET status=?,caption_text=COALESCE(verification_caption_text, caption_text),
            verification_caption_text=NULL, updated_at=? WHERE id=? AND verified_message_id IS NOT NULL""",
            (DraftStatus.VERIFIED.value, _now().isoformat(), draft_id),
        )
        await self.connection.commit()

    async def prepare_draft_delivery(self, draft: EventDraft, preview: PreparedPreview, template: TemplateData) -> None:
        await self.connection.execute(
            """UPDATE drafts SET description=?,agent_warnings_json=?,age_restriction=?,extra_info=?,
            pending_preview_json=?,template_json=?,generation_request_json=NULL,edit_prompt_message_id=NULL,
            status=?,updated_at=? WHERE id=?""",
            (draft.description, json.dumps(draft.agent_warnings, ensure_ascii=False), draft.age_restriction,
             draft.extra_info, preview.model_dump_json(),
             template.model_dump_json(), DraftStatus.PENDING_DELIVERY.value, _now().isoformat(), draft.id),
        )
        await self.connection.commit()

    async def remember_draft_template(self, draft_id: str, template: TemplateData) -> None:
        await self.connection.execute(
            "UPDATE drafts SET template_json=? WHERE id=? AND template_json IS NULL",
            (template.model_dump_json(), draft_id),
        )
        await self.connection.commit()

    async def record_delivered_preview(self, draft_id: str, preview: PreparedPreview, file_id: str) -> None:
        await self.connection.execute(
            """UPDATE drafts SET
            workflow_message_ids_json=json_insert(workflow_message_ids_json, '$[#]', ?),
            preview_captions_json=json_set(preview_captions_json, ?, ?),
            pending_preview_json=?, image_file_id=?, updated_at=? WHERE id=? AND status=?""",
            (preview.message_id, f'$."{preview.message_id}"', preview.text, preview.model_dump_json(), file_id, _now().isoformat(),
             draft_id, DraftStatus.PENDING_DELIVERY.value),
        )
        await self.connection.commit()

    async def forget_missing_preview(self, draft_id: str, message_id: int) -> None:
        await self.connection.execute(
            """UPDATE drafts SET pending_preview_json=json_set(pending_preview_json, '$.message_id', NULL),
            updated_at=? WHERE id=? AND status=? AND json_extract(pending_preview_json, '$.message_id')=?""",
            (_now().isoformat(), draft_id, DraftStatus.PENDING_DELIVERY.value, message_id),
        )
        await self.connection.commit()

    async def require_preview_correction(self, draft_id: str) -> None:
        await self.connection.execute(
            """UPDATE drafts SET pending_preview_json=json_set(pending_preview_json, '$.needs_correction', json('true')),
            updated_at=? WHERE id=? AND status=?""",
            (_now().isoformat(), draft_id, DraftStatus.PENDING_DELIVERY.value),
        )
        await self.connection.commit()

    async def require_replacement_poster(self, draft_id: str) -> None:
        await self.connection.execute(
            """UPDATE drafts SET pending_preview_json=json_set(pending_preview_json, '$.needs_photo', json('true')),
            updated_at=? WHERE id=? AND status=?""",
            (_now().isoformat(), draft_id, DraftStatus.PENDING_DELIVERY.value),
        )
        await self.connection.commit()

    async def replace_preview_poster(self, draft_id: str, file_id: str, path: Path) -> None:
        await self.connection.execute(
            """UPDATE drafts SET image_file_id=?, local_image_path=?, edit_prompt_message_id=NULL,
            pending_preview_json=json_remove(pending_preview_json, '$.needs_photo'), updated_at=?
            WHERE id=? AND status=?""",
            (file_id, str(path), _now().isoformat(), draft_id, DraftStatus.PENDING_DELIVERY.value),
        )
        await self.connection.commit()

    async def finish_draft_delivery(self, draft_id: str, *, delivered: bool) -> None:
        status = DraftStatus.READY if delivered else DraftStatus.ERROR
        await self.connection.execute(
            """UPDATE drafts SET
            caption_text=CASE WHEN ? AND json_extract(pending_preview_json,'$.manual')
                THEN json_extract(pending_preview_json,'$.text') ELSE caption_text END,
            pending_preview_json=NULL,status=?,updated_at=?
            WHERE id=? AND status=?""",
            (delivered, status.value, _now().isoformat(), draft_id, DraftStatus.PENDING_DELIVERY.value),
        )
        await self.connection.commit()

    async def pending_deliveries(self, user_id: int) -> list[tuple[str, str]]:
        return await self._drafts_with_status(user_id, DraftStatus.PENDING_DELIVERY, DraftStatus.PENDING_GENERATION)

    async def pending_deletions(self, user_id: int) -> list[tuple[str, str]]:
        return await self._drafts_with_status(user_id, DraftStatus.DELETING)

    async def _drafts_with_status(self, user_id: int, *statuses: DraftStatus) -> list[tuple[str, str]]:
        placeholders = ",".join("?" for _ in statuses)
        async with self.connection.execute(
            f"SELECT id,artist FROM drafts WHERE telegram_user_id=? AND status IN ({placeholders}) ORDER BY created_at",
            (user_id, *statuses),
        ) as cursor:
            return [(row["id"], row["artist"]) for row in await cursor.fetchall()]

    async def pending_verifications(self, user_id: int) -> list[tuple[str, str]]:
        async with self.connection.execute(
            """SELECT id,artist FROM drafts WHERE telegram_user_id=? AND verified_message_id IS NOT NULL
            AND status<>? ORDER BY created_at""",
            (user_id, DraftStatus.VERIFIED.value),
        ) as cursor:
            return [(row["id"], row["artist"]) for row in await cursor.fetchall()]

    async def record_preview_edit(self, draft_id: str, message_id: int, caption: str) -> None:
        await self.connection.execute(
            "UPDATE drafts SET unconfirmed_preview_edits_json=json_set(unconfirmed_preview_edits_json, ?, ?) WHERE id=?",
            (f'$."{message_id}"', caption, draft_id),
        )
        await self.connection.commit()

    async def confirm_verification_caption(self, draft_id: str, message_id: int, caption: str) -> None:
        path = f'$."{message_id}"'
        await self.connection.execute(
            """UPDATE drafts SET verification_caption_text=?,
            preview_captions_json=json_set(preview_captions_json, ?, ?),
            unconfirmed_preview_edits_json=json_remove(unconfirmed_preview_edits_json, ?)
            WHERE id=? AND verified_message_id=?""",
            (caption, path, caption, path, draft_id, message_id),
        )
        await self.connection.commit()

    async def update_draft_description(
        self, draft_id: str, description: str, warnings: list[str], *, caption_text: str | None = None,
        preview_message_id: int | None = None, preview_text: str | None = None,
    ) -> None:
        await self.connection.execute(
            """UPDATE drafts SET description=?,agent_warnings_json=?,caption_text=?,
            preview_captions_json=CASE WHEN ? IS NOT NULL THEN json_set(preview_captions_json, ?, ?)
                ELSE preview_captions_json END,
            unconfirmed_preview_edits_json=json_remove(unconfirmed_preview_edits_json, ?),
            status=?,updated_at=? WHERE id=?""",
            (description, json.dumps(warnings, ensure_ascii=False), caption_text,
             preview_message_id, f'$."{preview_message_id}"', preview_text, f'$."{preview_message_id}"',
             DraftStatus.READY.value, _now().isoformat(), draft_id),
        )
        await self.connection.commit()

    async def update_draft_caption(self, draft_id: str, caption: str) -> None:
        await self.connection.execute(
            "UPDATE drafts SET caption_text=?,edit_prompt_message_id=NULL,status=?,updated_at=? WHERE id=?",
            (caption, DraftStatus.READY.value, _now().isoformat(), draft_id),
        )
        await self.connection.commit()

    async def update_draft_status(self, draft_id: str, status: DraftStatus) -> None:
        await self.connection.execute("UPDATE drafts SET status=?,updated_at=? WHERE id=?", (status.value, _now().isoformat(), draft_id))
        await self.connection.commit()

    async def delete_draft(self, draft_id: str) -> None:
        await self.connection.execute("DELETE FROM drafts WHERE id=?", (draft_id,))
        await self.connection.commit()
