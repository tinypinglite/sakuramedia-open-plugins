from __future__ import annotations

from sakuramedia_bestjavporn_metadata.settings import Settings


def test_settings_defaults_and_i18n() -> None:
    settings = Settings()
    schema = Settings.model_json_schema()
    assert settings.timeout_seconds == 20
    assert settings.min_request_interval_seconds == 2.0
    assert schema["properties"]["timeout_seconds"]["title_i18n"] == {
        "zh-CN": "请求超时（秒）",
        "en": "Request timeout (seconds)",
    }
