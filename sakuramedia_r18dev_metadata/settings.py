"""R18.dev 离线元数据插件配置。"""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .translations import text, text_map

DEFAULT_DATASET_MANIFEST_URL = (
    "https://github.com/tinypinglite/sakuramedia-open-plugins/"
    "releases/download/r18dev-dataset/dataset-manifest.json"
)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metadata_language: Literal["auto", "zh-CN", "en", "ja"] = Field(
        default="auto",
        title="元数据语言",
        description="auto 跟随当前界面语言（中文环境用日文原名，英文环境优先英文）；也可固定为中文、英文或日文",
        json_schema_extra={
            "title_i18n": text_map("settings.metadata_language.title"),
            "description_i18n": text_map("settings.metadata_language.description"),
        },
    )
    dataset_manifest_url: str = Field(
        default=DEFAULT_DATASET_MANIFEST_URL,
        title="数据集清单地址",
        description="默认指向官方仓库 r18dev-dataset Release 的 dataset-manifest.json，可替换为镜像地址",
        json_schema_extra={
            "title_i18n": text_map("settings.dataset_manifest_url.title"),
            "description_i18n": text_map(
                "settings.dataset_manifest_url.description"
            ),
        },
    )
    mirror_url_prefix: str = Field(
        default="",
        title="GitHub 加速前缀（可选）",
        description="留空时先快速尝试 GitHub 直链，不通自动回退内置公共加速节点；填写后优先走该前缀（如 https://gh-proxy.com/）",
        json_schema_extra={
            "title_i18n": text_map("settings.mirror_url_prefix.title"),
            "description_i18n": text_map(
                "settings.mirror_url_prefix.description"
            ),
        },
    )
    timeout_seconds: int = Field(
        default=20,
        ge=1,
        le=120,
        title="请求超时（秒）",
        description="清单检查与封面/剧照下载的单次超时时间，默认 20 秒",
        json_schema_extra={
            "title_i18n": text_map("settings.timeout_seconds.title"),
            "description_i18n": text_map("settings.timeout_seconds.description"),
        },
    )
    download_timeout_seconds: int = Field(
        default=300,
        ge=30,
        le=1800,
        title="数据集下载超时（秒）",
        description="下载离线 SQLite 压缩包的总超时时间，默认 300 秒",
        json_schema_extra={
            "title_i18n": text_map("settings.download_timeout_seconds.title"),
            "description_i18n": text_map(
                "settings.download_timeout_seconds.description"
            ),
        },
    )

    @field_validator("dataset_manifest_url")
    @classmethod
    def _validate_manifest_url(cls, value: str) -> str:
        cleaned = (value or "").strip()
        parsed = urlsplit(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(text("settings.dataset_manifest_url.invalid"))
        return cleaned

    @field_validator("mirror_url_prefix")
    @classmethod
    def _validate_mirror_prefix(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            return ""
        parsed = urlsplit(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(text("settings.mirror_url_prefix.invalid"))
        return cleaned.rstrip("/") + "/"
