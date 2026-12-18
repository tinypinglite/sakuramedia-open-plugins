from __future__ import annotations

import json
from pathlib import Path

from sakuramedia_mgstage_metadata.plugin import PLUGIN_ID, register
from src.plugins import ALL_METADATA_FIELDS, HOST_API_VERSION, PluginContext
from src.plugins.extensions.metadata import (
    METADATA_SOURCE_EXTENSION_KEY,
    METADATA_SOURCE_V2_HOST_API_VERSION,
    validate_metadata_extension,
)
from src.plugins.loader import load_plugin_settings_model


def _context() -> PluginContext:
    return PluginContext(
        plugin_id=PLUGIN_ID,
        settings={},
        data_dir=Path("/tmp/mgstage-metadata-test"),
        plugin_root=Path(__file__).resolve().parents[1],
    )


def test_manifest_and_registration_match_host_api() -> None:
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    registration = register(_context())

    assert manifest["plugin_id"] == PLUGIN_ID
    assert manifest["host_api_version"] == METADATA_SOURCE_V2_HOST_API_VERSION
    assert manifest["host_api_version"] == HOST_API_VERSION
    assert registration.plugin_id == PLUGIN_ID
    assert registration.version == manifest["version"]
    assert registration.test_movie_number == "ABF-415"
    assert [ext.key for ext in registration.extensions] == [
        METADATA_SOURCE_EXTENSION_KEY
    ]

    metadata_source = validate_metadata_extension(
        plugin_id=PLUGIN_ID,
        extension=registration.extensions[0],
    )
    assert metadata_source.supported_number_kinds == ("standard",)
    assert metadata_source.provided_fields == (
        ALL_METADATA_FIELDS - frozenset({"director_name"})
    )


def test_settings_model_loads() -> None:
    model = load_plugin_settings_model(Path(__file__).parents[1])
    assert model is not None
    assert "timeout_seconds" in model.model_fields
    assert "min_request_interval_seconds" in model.model_fields
