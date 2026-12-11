"""Register JavLibrary metadata, stats and review sources."""

from __future__ import annotations

import json

from src.plugins import (
    ALL_METADATA_FIELDS,
    HOST_API_VERSION,
    METADATA_SOURCE_EXTENSION_KEY,
    REVIEWS_EXTENSION_KEY,
    STATS_SOURCE_EXTENSION_KEY,
    PluginContext,
    PluginExtension,
    PluginMetadataSource,
    PluginMovieReviewSource,
    PluginRegistration,
)

from .client import JavLibraryClient
from .constants import PLUGIN_ID
from .gateway import JavLibraryGateway
from .mapping_store import MappingStore
from .metadata import JavLibraryMetadataSource
from .reviews import JavLibraryReviewSource
from .settings import Settings
from .stats import build_stats_source
from .translations import text_map
from .plugin_paths import plugin_root

DISPLAY_NAME = "JavLibrary"
DISPLAY_NAME_I18N = text_map("manifest.display_name")
MANIFEST = json.loads(
    (plugin_root() / "manifest.json").read_text(encoding="utf-8")
)
VERSION = MANIFEST["version"]


def register(context: PluginContext) -> PluginRegistration:
    """Declare all JavLibrary sources without touching the network."""
    settings = Settings.model_validate(dict(context.settings))
    data_dir = context.data_dir
    i18n = context.i18n
    client = JavLibraryClient(
        host=settings.host,
        timeout_seconds=settings.timeout_seconds,
        request_interval_seconds=settings.min_request_interval_seconds,
        i18n=i18n,
    )
    gateway = JavLibraryGateway(
        client=client,
        store=MappingStore(data_dir / "javlibrary.sqlite3"),
    )
    metadata_impl = JavLibraryMetadataSource(
        gateway=gateway,
        data_dir=data_dir,
    )
    metadata_source = PluginMetadataSource(
        fetch_movie=metadata_impl.fetch_movie,
        fetch_metadata=metadata_impl.fetch_metadata,
        download_image=metadata_impl.download_image,
        supported_number_kinds=("standard",),
        provided_fields=ALL_METADATA_FIELDS
        - frozenset({"summary", "series_name"}),
    )
    review_source = PluginMovieReviewSource(
        fetch_reviews=JavLibraryReviewSource(
            gateway=gateway,
            i18n=i18n,
        ).fetch_reviews,
    )
    return PluginRegistration(
        plugin_id=PLUGIN_ID,
        display_name=DISPLAY_NAME,
        display_name_i18n=DISPLAY_NAME_I18N,
        version=VERSION,
        host_api_version=HOST_API_VERSION,
        test_movie_number="SSNI-888",
        extensions=(
            PluginExtension(
                key=METADATA_SOURCE_EXTENSION_KEY,
                data=metadata_source,
            ),
            PluginExtension(
                key=STATS_SOURCE_EXTENSION_KEY,
                data=build_stats_source(gateway),
            ),
            PluginExtension(
                key=REVIEWS_EXTENSION_KEY,
                data=review_source,
            ),
        ),
    )
