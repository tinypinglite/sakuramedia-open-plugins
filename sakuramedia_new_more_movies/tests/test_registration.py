from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel

from sakuramedia_new_more_movies import Settings, register
from src.config.config import Plugins
from src.plugins.loader import (
    PLUGIN_LOAD_ERRORS,
    check_plugin_dir,
    load_enabled_plugins,
    load_plugin_settings_model,
)
from src.plugins.manifest import load_manifest_from_file

PLUGIN_DIR = Path(__file__).resolve().parents[1]
_PLACEHOLDER_PATTERN = re.compile(r"\{[a-zA-Z0-9_]+\}")


def test_manifest_and_host_loader_registration() -> None:
    manifest = load_manifest_from_file(PLUGIN_DIR)

    assert manifest.plugin_id == "sakuramedia_new_more_movies"
    assert manifest.host_api_version == 18
    assert manifest.settings_model == "Settings"

    settings_model = load_plugin_settings_model(PLUGIN_DIR)
    assert settings_model is not None
    assert issubclass(settings_model, BaseModel)
    assert settings_model.__name__ == Settings.__name__

    registration = check_plugin_dir(plugin_dir=PLUGIN_DIR)
    assert registration.plugin_id == manifest.plugin_id
    assert registration.version == manifest.version
    assert registration.host_api_version == 18
    assert sorted(registration.display_name_i18n) == ["en", "zh-CN"]
    assert registration.extensions == ()
    assert [job.task_key for job in registration.jobs] == [
        "sakuramedia_new_more_movies_sync",
        "sakuramedia_new_more_movies_dmm_history",
    ]
    assert [job.default_cron for job in registration.jobs] == [
        "0 6 * * *",
        "0 4 * * *",
    ]

    registrations = load_enabled_plugins(
        Plugins(enabled=["sakuramedia_new_more_movies"]),
        root_dir=PLUGIN_DIR.parent,
    )
    assert len(registrations) == 1
    assert registrations[0].plugin_id == "sakuramedia_new_more_movies"
    assert not PLUGIN_LOAD_ERRORS
    assert callable(register)


def test_i18n_catalogs_have_matching_keys_and_placeholders() -> None:
    zh = json.loads((PLUGIN_DIR / "i18n" / "zh-CN.json").read_text(encoding="utf-8"))
    en = json.loads((PLUGIN_DIR / "i18n" / "en.json").read_text(encoding="utf-8"))

    assert set(zh) == set(en)
    for key in zh:
        zh_vars = set(_PLACEHOLDER_PATTERN.findall(zh[key]))
        en_vars = set(_PLACEHOLDER_PATTERN.findall(en[key]))
        assert zh_vars == en_vars, f"placeholder mismatch for {key}: {zh_vars} vs {en_vars}"
