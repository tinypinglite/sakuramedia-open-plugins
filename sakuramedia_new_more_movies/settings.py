"""插件配置模型。"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.i18n import current_language

from .dmm_client import DMM_MAX_TOTAL_ITEMS
from .translations import text, text_map

DEFAULT_HOST = "javdb581.com"
DEFAULT_MIN_RATING_COUNT = 5
DEFAULT_MAX_PAGES = 10
MAX_PAGES_LIMIT = 30
DEFAULT_PAGE_DELAY_SECONDS = 1.0
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_RETRIES = 2

DEFAULT_DMM_HISTORY_ENABLED = True
DEFAULT_DMM_MAX_ITEMS = DMM_MAX_TOTAL_ITEMS
DEFAULT_DMM_DAILY_IMPORT_LIMIT = 500
MAX_DMM_DAILY_IMPORT_LIMIT = 5000
DEFAULT_DMM_MIN_BOOKMARK_COUNT = 0
DEFAULT_DMM_REFRESH_INTERVAL_DAYS = 7
DEFAULT_DMM_FAILED_RETRY_DAYS = 7
DEFAULT_DMM_PAGE_DELAY_SECONDS = 0.5

_HOST_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")


class Settings(BaseModel):
    """更多影片插件配置。"""

    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={
            "title_i18n": text_map("settings.title"),
            "description_i18n": text_map("settings.description"),
        },
    )

    host: str = Field(
        default=DEFAULT_HOST,
        title="JavDB 域名",
        description="JavDB Web 镜像站域名，只填域名（如 javdb581.com），不要包含 http(s):// 或路径；域名失效时可自行替换",
        json_schema_extra={
            "title_i18n": text_map("settings.host.title"),
            "description_i18n": text_map("settings.host.description"),
        },
    )
    min_rating_count: int = Field(
        default=DEFAULT_MIN_RATING_COUNT,
        ge=0,
        title="最低评分人数",
        description="JavDB 追新任务：列表页评分人数低于该值的影片跳过不入库；默认 5，设为 0 表示不过滤",
        json_schema_extra={
            "title_i18n": text_map("settings.min_rating_count.title"),
            "description_i18n": text_map("settings.min_rating_count.description"),
        },
    )
    max_pages: int = Field(
        default=DEFAULT_MAX_PAGES,
        ge=1,
        le=MAX_PAGES_LIMIT,
        title="每次抓取页数",
        description="JavDB 追新任务：按发布日期降序从第 1 页起扫描有码最新列表的页数（每页 40 部，范围 1–30，默认 10）",
        json_schema_extra={
            "title_i18n": text_map("settings.max_pages.title"),
            "description_i18n": text_map("settings.max_pages.description"),
        },
    )
    page_delay_seconds: float = Field(
        default=DEFAULT_PAGE_DELAY_SECONDS,
        ge=0.0,
        le=60.0,
        title="翻页间隔（秒）",
        description="JavDB 追新任务：相邻两页列表请求之间的等待间隔，避免请求过快触发限流（默认 1.0 秒）",
        json_schema_extra={
            "title_i18n": text_map("settings.page_delay_seconds.title"),
            "description_i18n": text_map("settings.page_delay_seconds.description"),
        },
    )
    dmm_history_enabled: bool = Field(
        default=DEFAULT_DMM_HISTORY_ENABLED,
        title="启用 DMM 历史热门补库",
        description="开启后定时从 DMM 历史收藏榜拉取高人气有码影片清单到本地 SQLite，并按每日上限细水长流入库",
        json_schema_extra={
            "title_i18n": text_map("settings.dmm_history_enabled.title"),
            "description_i18n": text_map("settings.dmm_history_enabled.description"),
        },
    )
    dmm_max_items: int = Field(
        default=DEFAULT_DMM_MAX_ITEMS,
        ge=1,
        le=DMM_MAX_TOTAL_ITEMS,
        title="DMM 历史清单上限",
        description="从 DMM 按收藏人数降序最多拉取的历史影片总数（DMM 单次排序上限 10000，默认 10000）",
        json_schema_extra={
            "title_i18n": text_map("settings.dmm_max_items.title"),
            "description_i18n": text_map("settings.dmm_max_items.description"),
        },
    )
    dmm_daily_import_limit: int = Field(
        default=DEFAULT_DMM_DAILY_IMPORT_LIMIT,
        ge=1,
        le=MAX_DMM_DAILY_IMPORT_LIMIT,
        title="DMM 每次最多入库数量",
        description="DMM 历史补库单次任务最多尝试导入的影片数（默认 500，范围 1–5000）；已入库影片自动跳过不占额度，请结合所用元数据源限速按需调整",
        json_schema_extra={
            "title_i18n": text_map("settings.dmm_daily_import_limit.title"),
            "description_i18n": text_map(
                "settings.dmm_daily_import_limit.description"
            ),
        },
    )
    dmm_min_bookmark_count: int = Field(
        default=DEFAULT_DMM_MIN_BOOKMARK_COUNT,
        ge=0,
        title="DMM 最低收藏人数",
        description="DMM 历史补库：收藏人数低于该值的影片跳过不入库；默认 0 表示不过滤",
        json_schema_extra={
            "title_i18n": text_map("settings.dmm_min_bookmark_count.title"),
            "description_i18n": text_map(
                "settings.dmm_min_bookmark_count.description"
            ),
        },
    )
    dmm_refresh_interval_days: int = Field(
        default=DEFAULT_DMM_REFRESH_INTERVAL_DAYS,
        ge=0,
        le=90,
        title="DMM 清单刷新间隔（天）",
        description="本地 SQLite 历史清单隔多少天重新从 DMM 拉取更新（默认 7 天；设为 0 表示每次运行都刷新）",
        json_schema_extra={
            "title_i18n": text_map("settings.dmm_refresh_interval_days.title"),
            "description_i18n": text_map(
                "settings.dmm_refresh_interval_days.description"
            ),
        },
    )
    dmm_failed_retry_days: int = Field(
        default=DEFAULT_DMM_FAILED_RETRY_DAYS,
        ge=1,
        le=365,
        title="DMM 失败冷却天数",
        description="单部历史影片导入失败后等待多少天再重试，避免反复消耗每日额度（默认 7 天）",
        json_schema_extra={
            "title_i18n": text_map("settings.dmm_failed_retry_days.title"),
            "description_i18n": text_map(
                "settings.dmm_failed_retry_days.description"
            ),
        },
    )
    dmm_page_delay_seconds: float = Field(
        default=DEFAULT_DMM_PAGE_DELAY_SECONDS,
        ge=0.0,
        le=60.0,
        title="DMM 翻页间隔（秒）",
        description="刷新 DMM 历史清单时相邻分页请求之间的等待间隔（默认 0.5 秒）",
        json_schema_extra={
            "title_i18n": text_map("settings.dmm_page_delay_seconds.title"),
            "description_i18n": text_map(
                "settings.dmm_page_delay_seconds.description"
            ),
        },
    )
    timeout_seconds: float = Field(
        default=DEFAULT_TIMEOUT_SECONDS,
        ge=1.0,
        le=120.0,
        title="请求超时（秒）",
        description="单次网络请求的超时时间（范围 1–120，默认 20 秒）",
        json_schema_extra={
            "title_i18n": text_map("settings.timeout_seconds.title"),
            "description_i18n": text_map("settings.timeout_seconds.description"),
        },
    )
    max_retries: int = Field(
        default=DEFAULT_MAX_RETRIES,
        ge=0,
        le=5,
        title="最大重试次数",
        description="遇到网络异常或 429/5xx 响应时的最大重试次数（范围 0–5，默认 2）",
        json_schema_extra={
            "title_i18n": text_map("settings.max_retries.title"),
            "description_i18n": text_map("settings.max_retries.description"),
        },
    )

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        host = value.strip().lower()
        if not _HOST_PATTERN.fullmatch(host):
            raise ValueError(
                text("errors.host_invalid", locale=current_language())
            )
        return host
