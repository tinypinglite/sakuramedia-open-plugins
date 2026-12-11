"""AVMOO plugin settings."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .translations import text_map


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metadata_language: Literal["auto", "zh-CN", "en", "ja"] = Field(
        default="auto",
        title="元数据语言",
        description="auto 跟随当前界面语言；也可固定为中文、英文或日文",
        json_schema_extra={
            "title_i18n": text_map("settings.metadata_language.title"),
            "description_i18n": text_map(
                "settings.metadata_language.description"
            ),
        },
    )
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
        default=1.0,
        ge=0.2,
        le=60.0,
        title="APS 请求间隔（秒）",
        description="仅在 APS 进程内生效，默认 1 秒",
        json_schema_extra={
            "title_i18n": text_map(
                "settings.min_request_interval_seconds.title"
            ),
            "description_i18n": text_map(
                "settings.min_request_interval_seconds.description"
            ),
        },
    )
    actor_movies_lookback_days: int = Field(
        default=30,
        ge=1,
        le=365,
        title="演员影片增量回溯（天）",
        description="增量同步只交付最近 N 天发行的影片",
        json_schema_extra={
            "title_i18n": text_map(
                "settings.actor_movies_lookback_days.title"
            ),
            "description_i18n": text_map(
                "settings.actor_movies_lookback_days.description"
            ),
        },
    )
