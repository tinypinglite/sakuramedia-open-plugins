from __future__ import annotations

from sakuramedia_avmoo_metadata.settings import Settings


def test_settings_defaults_and_i18n() -> None:
    settings = Settings()
    schema = Settings.model_json_schema()
    assert settings.metadata_language == "auto"
    assert settings.timeout_seconds == 20
    assert settings.min_request_interval_seconds == 1.0
    assert settings.actor_movies_lookback_days == 30
    assert schema["properties"]["metadata_language"]["enum"] == [
        "auto",
        "zh-CN",
        "en",
        "ja",
    ]
    assert schema["properties"]["metadata_language"]["title_i18n"] == {
        "zh-CN": "元数据语言",
        "en": "Metadata language",
    }
    assert schema["properties"]["timeout_seconds"]["title_i18n"] == {
        "zh-CN": "请求超时（秒）",
        "en": "Request timeout (seconds)",
    }
