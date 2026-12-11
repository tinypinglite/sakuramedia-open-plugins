"""JavLibrary plugin settings."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .constants import DEFAULT_HOST
from .translations import text, text_map


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = Field(
        default=DEFAULT_HOST,
        title="JavLibrary mirror host",
        description="Mirror domain only, without scheme or path",
        json_schema_extra={
            "title_i18n": text_map("settings.host.title"),
            "description_i18n": text_map("settings.host.description"),
        },
    )
    timeout_seconds: int = Field(
        default=20,
        ge=1,
        le=120,
        title="Request timeout (seconds)",
        json_schema_extra={
            "title_i18n": text_map("settings.timeout_seconds.title"),
        },
    )
    min_request_interval_seconds: float = Field(
        default=3.0,
        ge=0.5,
        le=60.0,
        title="Request interval (seconds)",
        description="Minimum interval between JavLibrary page requests",
        json_schema_extra={
            "title_i18n": text_map(
                "settings.min_request_interval_seconds.title"
            ),
            "description_i18n": text_map(
                "settings.min_request_interval_seconds.description"
            ),
        },
    )

    @field_validator("host")
    @classmethod
    def _normalize_host(cls, value: str) -> str:
        raw = (value or "").strip()
        if "://" in raw:
            raw = raw.split("://", 1)[1]
        raw = raw.split("/", 1)[0].strip().lower()
        if not raw or " " in raw:
            raise ValueError(text("settings.host.invalid"))
        return raw
