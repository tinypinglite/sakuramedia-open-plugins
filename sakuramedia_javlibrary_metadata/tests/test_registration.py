from __future__ import annotations

from pathlib import Path

from src.plugins import (
    ALL_METADATA_FIELDS,
    HOST_API_VERSION,
    METADATA_SOURCE_EXTENSION_KEY,
    REVIEWS_EXTENSION_KEY,
    STATS_SOURCE_EXTENSION_KEY,
    PluginContext,
)
from src.plugins.extensions.metadata import validate_metadata_extension
from src.plugins.loader import load_plugin_settings_model
from src.plugins.manifest import load_manifest_from_file

from sakuramedia_javlibrary_metadata.plugin import (
    DISPLAY_NAME,
    PLUGIN_ID,
    register,
)

PLUGIN_ROOT = Path(__file__).parents[1]


def test_manifest_is_valid() -> None:
    manifest = load_manifest_from_file(PLUGIN_ROOT)

    assert manifest.plugin_id == PLUGIN_ID
    assert manifest.display_name == DISPLAY_NAME
    assert manifest.version == "0.2.0-beta.1"
    assert manifest.host_api_version == HOST_API_VERSION
    assert manifest.settings_model == "Settings"


def test_settings_model_resolves_from_package_root() -> None:
    model = load_plugin_settings_model(PLUGIN_ROOT)

    assert model is not None
    assert "host" in model.model_fields
    assert "timeout_seconds" in model.model_fields
    assert "min_request_interval_seconds" in model.model_fields


def test_registration_matches_manifest(tmp_path: Path) -> None:
    registration = register(
        PluginContext(
            plugin_id=PLUGIN_ID,
            settings={},
            data_dir=tmp_path / "data",
            plugin_root=PLUGIN_ROOT,
        )
    )

    assert registration.plugin_id == PLUGIN_ID
    assert registration.display_name == DISPLAY_NAME
    assert registration.version == "0.2.0-beta.1"
    assert registration.host_api_version == HOST_API_VERSION
    assert registration.test_movie_number == "SSNI-888"
    assert {extension.key for extension in registration.extensions} == {
        METADATA_SOURCE_EXTENSION_KEY,
        STATS_SOURCE_EXTENSION_KEY,
        REVIEWS_EXTENSION_KEY,
    }
    metadata_extension = next(
        extension
        for extension in registration.extensions
        if extension.key == METADATA_SOURCE_EXTENSION_KEY
    )
    source = validate_metadata_extension(
        plugin_id=PLUGIN_ID, extension=metadata_extension
    )
    assert callable(source.fetch_movie)
    assert callable(source.fetch_metadata)
    assert callable(source.download_image)
    assert source.supported_number_kinds == ("standard",)
    assert source.supported_prefixes == ()
    assert source.excluded_prefixes == ()
    assert source.provided_fields == ALL_METADATA_FIELDS - frozenset(
        {"summary", "series_name"}
    )
