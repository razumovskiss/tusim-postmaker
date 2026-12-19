from __future__ import annotations

import json
from functools import cached_property
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


ROOT_DIR = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    """Process configuration. Secrets are never sent to logs."""

    model_config = SettingsConfigDict(
        env_file=ROOT_DIR / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    telegram_bot_token: SecretStr = Field(alias="TELEGRAM_BOT_TOKEN")
    allowed_telegram_user_id: int = Field(alias="ALLOWED_TELEGRAM_USER_ID")
    antispam_chat_id: int | None = Field(default=None, lt=0, alias="ANTISPAM_CHAT_ID")
    antispam_luna_enabled: bool = Field(default=False, alias="ANTISPAM_LUNA_ENABLED")
    agent_provider: Literal["api", "deepseek", "codex"] = Field(default="api", alias="AGENT_PROVIDER")
    aikeys_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("AIKEYS_API_KEY", "DEEPSEEK_API_KEY"),
    )
    aikeys_model: str = Field(
        default="gpt-6-luna", validation_alias=AliasChoices("AIKEYS_MODEL", "DEEPSEEK_MODEL"),
    )
    aikeys_timeout_seconds: int = Field(
        default=75, ge=15, le=300,
        validation_alias=AliasChoices("AIKEYS_TIMEOUT_SECONDS", "DEEPSEEK_TIMEOUT_SECONDS"),
    )
    codex_model: str | None = Field(default=None, alias="CODEX_MODEL")
    codex_reasoning_effort: str = Field(default="low", alias="CODEX_REASONING_EFFORT")
    codex_verbosity: str = Field(default="low", alias="CODEX_VERBOSITY")
    codex_timeout_seconds: int = Field(default=75, ge=15, le=300, alias="CODEX_TIMEOUT_SECONDS")

    @property
    def root_dir(self) -> Path:
        return ROOT_DIR

    @property
    def data_dir(self) -> Path:
        return ROOT_DIR / "data"

    @property
    def database_path(self) -> Path:
        return self.data_dir / "tusim.db"

    @property
    def images_dir(self) -> Path:
        return self.data_dir / "images"

    @property
    def runtime_dir(self) -> Path:
        return self.data_dir / "runtime"

    @property
    def template_path(self) -> Path:
        return self.data_dir / "template.json"

    @property
    def venues_seed_path(self) -> Path:
        return ROOT_DIR / "config" / "venues.json"

    @cached_property
    def app_defaults(self) -> dict[str, object]:
        with (ROOT_DIR / "config" / "settings.json").open(encoding="utf-8") as file:
            return json.load(file)

    @property
    def default_time(self) -> str:
        return str(self.app_defaults["default_time"])

    @property
    def caption_limit(self) -> int:
        return int(self.app_defaults["caption_limit"])
