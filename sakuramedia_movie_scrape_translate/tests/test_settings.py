from pathlib import Path

import pytest
from pydantic import ValidationError
from sakuramedia_movie_scrape_translate.settings import DmmSettings

from src.plugins.i18n import localize_json_schema, validate_plugin_catalogs
from src.plugins.settings_schema import settings_defaults


def test_translation_is_disabled_with_deepseek_presets() -> None:
    settings = DmmSettings.model_validate({})

    assert settings.translation_enabled is False
    assert settings.api_key == ""
    assert settings.base_url == "https://api.deepseek.com"
    assert settings.model == "deepseek-flash"
    assert settings.reasoning_effort == "none"
    assert settings.api_type == "chat_completions"
    assert settings.translation_timeout_seconds == 60.0
    assert settings.request_timeout_seconds == 20.0
    assert settings.request_interval_seconds == 1.0


def test_unknown_api_type_and_reasoning_effort_are_rejected() -> None:
    with pytest.raises(ValidationError, match="api_type"):
        DmmSettings(api_type="unknown")
    with pytest.raises(ValidationError, match="reasoning_effort"):
        DmmSettings(reasoning_effort="unknown")


def test_enabled_translation_validates_target_and_deepseek_api_key() -> None:
    with pytest.raises(ValidationError, match="base_url"):
        DmmSettings(translation_enabled=True, base_url="", model="gpt")
    with pytest.raises(ValidationError, match="http"):
        DmmSettings(translation_enabled=True, base_url="localhost:1234", model="gpt")
    with pytest.raises(ValidationError, match="/chat/completions"):
        DmmSettings(
            translation_enabled=True,
            base_url="https://api.deepseek.com/v1/chat/completions",
            api_key="sk-test",
        )
    with pytest.raises(ValidationError, match="model"):
        DmmSettings(
            translation_enabled=True,
            base_url="https://example.test",
            model="",
        )
    with pytest.raises(ValidationError, match="api_key"):
        DmmSettings(translation_enabled=True)

    deepseek = DmmSettings(
        translation_enabled=True,
        base_url="https://api.deepseek.com/v1/",
        api_key="sk-test",
    )
    assert deepseek.base_url == "https://api.deepseek.com"
    assert deepseek.model == "deepseek-flash"

    local = DmmSettings(
        translation_enabled=True,
        base_url="http://localhost:11434",
        model="gemma4:31b",
    )
    assert local.base_url == "http://localhost:11434"
    assert local.api_key == ""


def test_unset_reasoning_effort_is_auto_for_non_deepseek_hosts() -> None:
    saved_before_upgrade = {
        "translation_enabled": True,
        "base_url": "https://ollama.com",
        "api_key": "key",
        "model": "gemma4:31b",
    }
    assert DmmSettings.model_validate(saved_before_upgrade).reasoning_effort == "auto"
    explicit = DmmSettings.model_validate(
        {**saved_before_upgrade, "reasoning_effort": "none"}
    )
    assert explicit.reasoning_effort == "none"
    assert DmmSettings.model_validate({}).reasoning_effort == "none"


def test_schema_exposes_field_descriptions_and_i18n() -> None:
    plugin_dir = Path(__file__).resolve().parents[1]
    assert validate_plugin_catalogs(plugin_dir) == []

    raw_schema = DmmSettings.model_json_schema()
    for name, prop in raw_schema["properties"].items():
        assert prop.get("title"), name
        assert prop.get("description"), name
        assert set(prop.get("title_i18n", {})) == {"zh-CN", "en"}, name
        assert set(prop.get("description_i18n", {})) == {"zh-CN", "en"}, name

    zh_schema = localize_json_schema(raw_schema, locale="zh-CN")
    en_schema = localize_json_schema(raw_schema, locale="en")
    assert zh_schema["properties"]["api_key"]["description"] != ""
    assert en_schema["properties"]["api_key"]["description"] != ""
    assert (
        zh_schema["properties"]["api_key"]["title"]
        != en_schema["properties"]["api_key"]["title"]
    )
    assert settings_defaults(DmmSettings)["base_url"] == "https://api.deepseek.com"
    assert settings_defaults(DmmSettings)["model"] == "deepseek-flash"
    assert settings_defaults(DmmSettings)["reasoning_effort"] == "none"
