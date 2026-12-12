from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class DraftStatus(str, Enum):
    CREATING = "CREATING"
    PENDING_GENERATION = "PENDING_GENERATION"
    PENDING_DELIVERY = "PENDING_DELIVERY"
    READY = "READY"
    EDITING = "EDITING"
    ERROR = "ERROR"
    VERIFIED = "VERIFIED"
    DELETING = "DELETING"


class Venue(BaseModel):
    key: str
    name: str
    address: str
    aliases: list[str] = Field(default_factory=list)


class ParsedCaption(BaseModel):
    raw_caption: str
    suggested_url: str | None = None
    artist: str | None = None
    date: str | None = None
    invalid_date: bool = False
    date_needs_confirmation: bool = False
    time: str = "19:00"
    time_explicit: bool = False
    time_needs_confirmation: bool = False
    event_url: str | None = None
    venue: Venue | None = None
    venue_address: str | None = None
    address_needs_confirmation: bool = False
    unknown_venue_name: str | None = None


DEFAULT_CITY = "Ростов-на-Дону"


class PendingEvent(BaseModel):
    """Facts collected before the draft is handed to Codex."""

    telegram_user_id: int
    city: str = DEFAULT_CITY
    telegram_message_id: int
    photo_file_id: str
    local_image_path: str
    source_caption: str = ""
    artist: str | None = None
    date: str | None = None
    previous_date: str | None = None
    promo_code: str | None = None
    invalid_date: bool = False
    date_needs_confirmation: bool = False
    time_needs_confirmation: bool = False
    source_notice: str | None = None
    time: str = "19:00"
    venue_key: str | None = None
    venue_name: str | None = None
    venue_address: str | None = None
    address_needs_confirmation: bool = False
    unknown_venue_name: str | None = None
    event_url: str | None = None
    source_url: str | None = None
    source_provider: str | None = None
    source_description: str | None = None
    source_fetched_at: datetime | None = None
    source_fields: list[str] = Field(default_factory=list)
    user_fields: list[str] = Field(default_factory=list)
    source_enriched: bool = False
    source_confirmed: bool = False
    source_time_needs_confirmation: bool = False
    source_time_venue_name: str | None = None
    source_time_venue_address: str | None = None
    source_time_year: int | None = None
    venue_save_decided: bool = True
    age_restriction: str | None = None
    workflow_message_ids: list[int] = Field(default_factory=list)

    def is_ready(self) -> bool:
        return all((self.artist, self.date, self.venue_name, self.venue_address, self.event_url))


class VerificationCleanup(BaseModel):
    remaining_message_ids: list[int]
    has_undeletable_messages: bool


class EventDraft(BaseModel):
    id: str
    telegram_user_id: int
    city: str = DEFAULT_CITY
    telegram_message_id: int | None = None
    artist: str
    date: str
    previous_date: str | None = None
    promo_code: str | None = None
    time: str
    venue_key: str | None = None
    venue_name: str
    venue_address: str
    event_url: str
    source_url: str | None = None
    source_provider: str | None = None
    source_description: str | None = None
    source_fetched_at: datetime | None = None
    source_fields: list[str] = Field(default_factory=list)
    description: str
    age_restriction: str | None = None
    extra_info: str | None = None
    agent_warnings: list[str] = Field(default_factory=list)
    image_file_id: str
    local_image_path: str
    status: DraftStatus = DraftStatus.CREATING
    pending_preview: PreparedPreview | None = None
    generation_request: PendingEvent | None = None
    template: TemplateData | None = None
    verified_message_id: int | None = None
    verification_caption_text: str | None = None
    verification_cleanup: VerificationCleanup | None = None
    unconfirmed_preview_edits: dict[int, str] = Field(default_factory=dict)
    caption_text: str | None = None
    workflow_message_ids: list[int] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    @property
    def verification_started(self) -> bool:
        return self.verified_message_id is not None or self.status == DraftStatus.VERIFIED


class StoredEntity(BaseModel):
    """JSON-safe Telegram entity with offsets relative to its rich fragment."""

    model_config = ConfigDict(extra="allow")

    type: str
    offset: int
    length: int
    url: str | None = None
    user: dict[str, Any] | None = None
    language: str | None = None
    custom_emoji_id: str | None = None


class PreparedPreview(BaseModel):
    text: str
    entities: list[StoredEntity]
    message_id: int | None = None
    manual: bool = False
    allow_regeneration: bool = True
    needs_correction: bool = False
    needs_photo: bool = False


class RichFragment(BaseModel):
    text: str = ""
    entities: list[StoredEntity] = Field(default_factory=list)


class HeaderTemplate(BaseModel):
    prefix: RichFragment = Field(default_factory=RichFragment)
    suffix: str = " В РОСТОВЕ-НА-ДОНУ!"
    uppercase_artist: bool = True
    style_entities: list[StoredEntity] = Field(default_factory=list)


class EventInfoTemplate(BaseModel):
    date_prefix: RichFragment = Field(default_factory=lambda: RichFragment(text="📅 "))
    time_prefix: RichFragment = Field(default_factory=lambda: RichFragment(text="🕖 "))
    venue_prefix: RichFragment = Field(default_factory=lambda: RichFragment(text="📍 "))
    address_prefix: RichFragment = Field(default_factory=lambda: RichFragment(text="🏠 "))


class TicketsTemplate(BaseModel):
    before_link: RichFragment = Field(default_factory=lambda: RichFragment(text="Билеты "))
    link_text: str = "здесь"
    after_link: str = ""


class TemplateData(BaseModel):
    schema_version: int = 1
    captured_at: datetime
    header: HeaderTemplate = Field(default_factory=HeaderTemplate)
    event_info: EventInfoTemplate = Field(default_factory=EventInfoTemplate)
    tickets: TicketsTemplate = Field(default_factory=TicketsTemplate)
    footer: RichFragment = Field(default_factory=RichFragment)
    source_text: str = ""
