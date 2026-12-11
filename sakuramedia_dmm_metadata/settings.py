"""DMM / FANZA plugin settings."""

from pydantic import BaseModel, ConfigDict, Field

from .translations import text_map


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeout_seconds: int = Field(
        default=20,
        ge=1,
        le=120,
        title="请求超时（秒）",
        json_schema_extra={
            "title_i18n": text_map("settings.timeout_seconds.title"),
        },
    )
    min_request_interval_seconds: float = Field(
        default=0.5,
        ge=0.1,
        le=60.0,
        title="APS 请求间隔（秒）",
        description="仅在 APS 进程内生效，默认 0.5 秒",
        json_schema_extra={
            "title_i18n": text_map(
                "settings.min_request_interval_seconds.title"
            ),
            "description_i18n": text_map(
                "settings.min_request_interval_seconds.description"
            ),
        },
    )
