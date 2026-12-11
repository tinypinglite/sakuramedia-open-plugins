from __future__ import annotations

import json
from pathlib import Path

from sakuramedia_guangyapan_provider.plugin import PLUGIN_ID, register
from src.plugins import PluginContext
from src.plugins.extensions.media_provider import validate_media_provider_extension
from src.plugins.provider_protocol import MEDIA_PROVIDER_EXTENSION_KEY


def test_registration_declares_provider(tmp_path: Path) -> None:
    manifest = json.loads((Path(__file__).parents[1] / "manifest.json").read_text(encoding="utf-8"))
    registration = register(
        PluginContext(plugin_id=PLUGIN_ID, settings={}, data_dir=tmp_path / "plugin-data")
    )
    extension = registration.extensions[0]
    bundle = validate_media_provider_extension(plugin_id=PLUGIN_ID, extension=extension)

    assert registration.host_api_version == manifest["host_api_version"]
    assert manifest["version"] == "0.2.0-beta.2"
    assert manifest["host_api_version"] == 20
    assert extension.key == MEDIA_PROVIDER_EXTENSION_KEY
    assert bundle.provider_key == "guangyapan"
    assert bundle.playback_deliveries == ("redirect", "proxy")
    assert bundle.merged_playback_format == "mp4"
    assert bundle.downloads is not None
    assert tuple(bundle.downloads.config_fields) == ()
    assert bundle.library_login.start_url == "https://www.guangyapan.com/"
    assert bundle.library_login.allowed_hosts == ("guangyapan.com",)
    assert bundle.library_login.local_storage_captures[0].origin == (
        "https://www.guangyapan.com"
    )
    assert bundle.library_login.local_storage_captures[0].required_json_keys == (
        "refresh_token",
    )
    assert bundle.library_login.managed_config_keys == ("refresh_token",)

    fields = {field.key: field for field in bundle.library_config_fields}
    assert fields["refresh_token"].input == "secret"
    assert fields["refresh_token"].required is True
    assert fields["refresh_token"].read_only is False
    assert fields["media_root_path"].input == "path"
    assert fields["media_root_path"].required is True
    assert fields["downloads_root_path"].input == "path"
    assert fields["downloads_root_path"].required is False
    for key in ("account_uid", "media_root_id", "downloads_root_id", "account_state"):
        assert fields[key].read_only is True
        assert fields[key].required is False

    assert [job.task_key for job in registration.jobs] == [
        "sakuramedia_guangyapan_cleanup_empty_media_dirs",
        "sakuramedia_guangyapan_clear_recycle_bin",
        "sakuramedia_guangyapan_cleanup_imported_downloads",
    ]
    for job in registration.jobs:
        # 宿主 loader 禁止插件自填来源与引用宿主 Scheduler 字段
        assert job.plugin_id is None
        assert job.cron_setting is None
        assert job.manual_only is True
        assert job.params_schema is not None
    assert registration.jobs[2].default_cron is None
    assert registration.jobs[2].notify_result is False
    assert manifest["settings_model"] == "GuangyapanProviderSettings"


def test_registration_settings_model_and_auto_delete_after_import(tmp_path: Path) -> None:
    import pytest
    from pydantic import ValidationError
    from sakuramedia_guangyapan_provider import GuangyapanProviderSettings

    from src.plugins.loader import load_plugin_settings_model

    plugin_dir = Path(__file__).parents[1]
    loaded_model = load_plugin_settings_model(plugin_dir)
    assert loaded_model is not None
    assert loaded_model.__name__ == "GuangyapanProviderSettings"
    assert loaded_model().auto_delete_after_import is False
    assert GuangyapanProviderSettings().auto_delete_after_import is False
    with pytest.raises(ValidationError):
        GuangyapanProviderSettings(unknown_field=1)

    registration = register(
        PluginContext(
            plugin_id=PLUGIN_ID,
            settings={"auto_delete_after_import": True},
            data_dir=tmp_path / "plugin-data",
        )
    )
    job = next(
        item
        for item in registration.jobs
        if item.task_key == "sakuramedia_guangyapan_cleanup_imported_downloads"
    )
    assert job.manual_only is False
    assert job.default_cron == "*/15 * * * *"
    assert job.params_schema is None
    assert job.notify_result is False
    assert callable(job.should_enqueue)
