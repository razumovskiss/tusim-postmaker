from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from app.models import PendingEvent


MIN_DESCRIPTION_WORDS = 30
DESCRIPTION_WORD_RE = re.compile(r"[^\W_]+(?:[-‑'’][^\W_]+)*")
DESCRIPTION_URL_RE = re.compile(
    r"https?://|www\.|\b[\w-]+\.(?:рф|com|org|net|info|events|[a-z]{2})(?=[/\s.,;!?)]|$)",
    re.IGNORECASE,
)
RUSSIAN_WORD_RE = re.compile(r"[а-яё]", re.IGNORECASE)
PROMO_LABEL_RE = re.compile(r"\bпромо[- ]?код\w*\b", re.IGNORECASE)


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
    description: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1200)]
    age_restriction: str | None
    extra_info: str | None
    warnings: list[str]

    @field_validator("description")
    @classmethod
    def check_word_count(cls, value: str) -> str:
        words = DESCRIPTION_WORD_RE.findall(value)
        if not MIN_DESCRIPTION_WORDS <= len(words) <= 60:
            raise ValueError("Description must contain 30–60 words")
        if DESCRIPTION_URL_RE.search(value):
            raise ValueError("Description must not contain URLs")
        if PROMO_LABEL_RE.search(value):
            raise ValueError("Promo codes belong to the editor-controlled ticket section")
        if sum(bool(RUSSIAN_WORD_RE.search(word)) for word in words) * 2 <= len(words):
            raise ValueError("Description must contain Russian prose")
        return value
