from __future__ import annotations

import pytest
from pydantic import ValidationError

from sakuramedia_new_more_movies.settings import (
    DEFAULT_DMM_DAILY_IMPORT_LIMIT,
    DEFAULT_DMM_MAX_ITEMS,
    DEFAULT_HOST,
    DEFAULT_MAX_PAGES,
    DEFAULT_MIN_RATING_COUNT,
    MAX_PAGES_LIMIT,
    Settings,
)
from src.plugins.i18n import localize_json_schema


def test_settings_defaults() -> None:
    settings = Settings()

    assert settings.host == DEFAULT_HOST
    assert settings.min_rating_count == DEFAULT_MIN_RATING_COUNT == 5
    assert settings.max_pages == DEFAULT_MAX_PAGES == 10
    assert settings.page_delay_seconds == 1.0
    assert settings.dmm_history_enabled is True
    assert settings.dmm_max_items == DEFAULT_DMM_MAX_ITEMS == 10000
    assert settings.dmm_daily_import_limit == DEFAULT_DMM_DAILY_IMPORT_LIMIT == 500
    assert settings.dmm_min_bookmark_count == 0
    assert settings.dmm_refresh_interval_days == 7
    assert settings.dmm_failed_retry_days == 7
    assert settings.dmm_page_delay_seconds == 0.5
    assert settings.timeout_seconds == 20.0
    assert settings.max_retries == 2


def test_settings_normalizes_host_and_accepts_bounds() -> None:
    settings = Settings(
        host="  JavDB582.COM  ",
        min_rating_count=0,
        max_pages=MAX_PAGES_LIMIT,
        page_delay_seconds=0.0,
        dmm_max_items=10000,
        dmm_daily_import_limit=1000,
        dmm_refresh_interval_days=0,
    )

    assert settings.host == "javdb582.com"
    assert settings.min_rating_count == 0
    assert settings.max_pages == 30
    assert settings.dmm_max_items == 10000
    assert settings.dmm_daily_import_limit == 1000
    assert settings.dmm_refresh_interval_days == 0


@pytest.mark.parametrize(
    "bad_host",
    [
        "",
        "https://javdb581.com",
        "javdb581.com/censored",
        "javdb581.com:443",
        "-bad.com",
    ],
)
def test_settings_rejects_invalid_host(bad_host: str) -> None:
    with pytest.raises(ValidationError):
        Settings(host=bad_host)


@pytest.mark.parametrize("bad_pages", [0, -1, 31])
def test_settings_rejects_max_pages_out_of_range(bad_pages: int) -> None:
    with pytest.raises(ValidationError):
        Settings(max_pages=bad_pages)


@pytest.mark.parametrize("bad_max_items", [0, -1, 10001])
def test_settings_rejects_dmm_max_items_out_of_range(bad_max_items: int) -> None:
    with pytest.raises(ValidationError):
        Settings(dmm_max_items=bad_max_items)


@pytest.mark.parametrize("bad_daily_limit", [0, -1, 5001])
def test_settings_rejects_dmm_daily_limit_out_of_range(bad_daily_limit: int) -> None:
    with pytest.raises(ValidationError):
        Settings(dmm_daily_import_limit=bad_daily_limit)


def test_settings_rejects_negative_min_rating_count() -> None:
    with pytest.raises(ValidationError):
        Settings(min_rating_count=-1)


def test_settings_schema_annotations_localize_for_zh_and_en() -> None:
    raw_schema = Settings.model_json_schema()
    zh_schema = localize_json_schema(raw_schema, locale="zh-CN")
    en_schema = localize_json_schema(raw_schema, locale="en")

    assert zh_schema is not None and en_schema is not None
    assert zh_schema["title"] == "SakuraMedia 更多影片配置"
    assert en_schema["title"] == "SakuraMedia More Movies Settings"
    assert zh_schema["description"]
    assert en_schema["description"]

    for field_name in Settings.model_fields:
        assert zh_schema["properties"][field_name]["title"]
        assert zh_schema["properties"][field_name]["description"]
        assert en_schema["properties"][field_name]["title"]
        assert en_schema["properties"][field_name]["description"]
        assert (
            zh_schema["properties"][field_name]["title"]
            != en_schema["properties"][field_name]["title"]
        )
