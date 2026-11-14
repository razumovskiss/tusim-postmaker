from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.models import PendingEvent


class AgentRequest(BaseModel):
    event: PendingEvent
    image_path: Path
    style_examples: str = ""
    previous_description: str | None = None
    shorten: bool = False
    allow_external_research: bool = False


class AgentResult(BaseModel):
    """The only data the model can return to the rest of the application."""

    model_config = ConfigDict(extra="forbid")

    # Nullable is not optional: the wire contract requires every property.
    artist: str | None
    description: str = Field(min_length=1, max_length=1200)
    age_restriction: str | None
    extra_info: str | None
    warnings: list[str]
