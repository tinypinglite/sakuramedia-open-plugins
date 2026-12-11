from __future__ import annotations

import json
from pathlib import Path

from src.plugins import ALL_METADATA_FIELDS, HOST_API_VERSION, PluginContext
from src.plugins.extensions.metadata import (
    METADATA_SOURCE_EXTENSION_KEY,
    METADATA_SOURCE_V2_HOST_API_VERSION,
    validate_metadata_extension,
)
from src.plugins.loader import check_plugin_dir

from sakuramedia_r18dev_metadata.plugin import DISPLAY_NAME, PLUGIN_ID, register


def test_registration_declares_metadata_source_and_sync_job(tmp_path: Path) -> None:
    plugin_dir = Path(__file__).parents[1]
    manifest = json.loads((plugin_dir / "manifest.json").read_text(encoding="utf-8"))
    registration = register(
        PluginContext(plugin_id=PLUGIN_ID, settings={}, data_dir=tmp_path / "data")
    )
    assert manifest["plugin_id"] == PLUGIN_ID
    assert manifest["display_name"] == DISPLAY_NAME
    assert manifest["host_api_version"] == METADATA_SOURCE_V2_HOST_API_VERSION
    assert registration.host_api_version == HOST_API_VERSION
    assert registration.test_movie_number == "SSIS-001"
    assert [extension.key for extension in registration.extensions] == [
        METADATA_SOURCE_EXTENSION_KEY
    ]
    source = validate_metadata_extension(
        plugin_id=PLUGIN_ID, extension=registration.extensions[0]
    )
    assert callable(source.fetch_movie)
    assert callable(source.fetch_metadata)
    assert callable(source.download_image)
    assert callable(source.fetch_actor_movies)
    assert source.supported_number_kinds == ("standard",)
    assert source.provided_fields == ALL_METADATA_FIELDS - frozenset({"summary"})

    assert len(registration.jobs) == 1
    job = registration.jobs[0]
    assert job.task_key == "sakuramedia_r18dev_metadata_sync_dataset"
    assert job.default_cron == "30 13 * * *"
    assert job.manual_trigger_allowed is True
    assert set(job.cli_help_i18n) == {"zh-CN", "en"}

    # 宿主真实插件目录校验（白名单导入、manifest、i18n 与注册契约）。
    checked = check_plugin_dir(plugin_dir=plugin_dir)
    assert checked.plugin_id == PLUGIN_ID
    assert checked.version == manifest["version"]
