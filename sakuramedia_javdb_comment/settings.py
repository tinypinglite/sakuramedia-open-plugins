"""插件配置。"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .translations import text_map


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = Field(
        default="jdforrepam.com",
        title="JavDB 主机",
        description="只填写域名，例如 jdforrepam.com",
        json_schema_extra={
            "title_i18n": text_map("settings.host.title"),
            "description_i18n": text_map("settings.host.description"),
        },
    )
    username: str = Field(
        default="",
        title="用户名",
        json_schema_extra={"title_i18n": text_map("settings.username.title")},
    )
    password: str = Field(
        default="",
        title="密码",
        json_schema_extra={
            "format": "password",
            "title_i18n": text_map("settings.password.title"),
        },
    )
    timeout_seconds: float = Field(
        default=60.0,
        ge=1.0,
        le=300.0,
        title="请求超时（秒）",
        json_schema_extra={"title_i18n": text_map("settings.timeout_seconds.title")},
    )
    max_retries: int = Field(
        default=1,
        ge=0,
        le=5,
        title="最大重试次数",
        json_schema_extra={"title_i18n": text_map("settings.max_retries.title")},
    )
    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        host = value.strip().lower()
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
            raise ValueError("host 必须是域名，不能包含协议、端口或路径")
        return host

    @field_validator("username")
    @classmethod
    def strip_username(cls, value: str) -> str:
        return value.strip()
