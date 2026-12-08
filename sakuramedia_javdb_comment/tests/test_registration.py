from __future__ import annotations

import json
from pathlib import Path

from src.plugins import HOST_API_VERSION, PluginContext
from src.plugins.extensions.reviews import (
    REVIEWS_EXTENSION_KEY,
    REVIEWS_HOST_API_VERSION,
    validate_reviews_extension,
)
from src.plugins.loader import load_plugin_settings_model

from sakuramedia_javdb_comment.plugin import PLUGIN_ID, register


def test_settings_model_resolves_from_package_root() -> None:
    model = load_plugin_settings_model(Path(__file__).parents[1])
    assert model is not None
    assert "host" in model.model_fields


def test_registration_declares_reviews_only(tmp_path: Path) -> None:
    root = Path(__file__).parents[1]
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    registration = register(
        PluginContext(
            plugin_id=PLUGIN_ID,
            settings={},
            data_dir=tmp_path / "data",
            plugin_root=root,
        )
    )
    assert manifest["plugin_id"] == PLUGIN_ID
    assert REVIEWS_HOST_API_VERSION <= manifest["host_api_version"] <= HOST_API_VERSION
    assert registration.host_api_version == HOST_API_VERSION
    assert registration.test_movie_number == "SSIS-001"
    assert [extension.key for extension in registration.extensions] == [
        REVIEWS_EXTENSION_KEY,
    ]
    reviews = validate_reviews_extension(
        plugin_id=PLUGIN_ID, extension=registration.extensions[0]
    )
    assert callable(reviews.fetch_reviews)
