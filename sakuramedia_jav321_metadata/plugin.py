"""Register the JAV321 metadata source."""

from __future__ import annotations

import json

from src.plugins import (
    HOST_API_VERSION,
    METADATA_SOURCE_EXTENSION_KEY,
    PluginContext,
    PluginExtension,
    PluginMetadataSource,
    PluginRegistration,
)

from .plugin_paths import plugin_root
from .rate_limit import RateLimiter, is_aps_process
from .settings import Settings
from .source import Jav321MetadataSource
from .translations import text_map

PLUGIN_ID = "sakuramedia_jav321_metadata"
DISPLAY_NAME = "JAV321"
DISPLAY_NAME_I18N = text_map("manifest.display_name")
MANIFEST = json.loads(
    (plugin_root() / "manifest.json").read_text(encoding="utf-8")
)
VERSION = MANIFEST["version"]
PROVIDED_FIELDS = frozenset(
    {
        "title",
        "release_date",
        "duration_minutes",
        "cover_image",
        "summary",
        "maker_name",
        "series_name",
        "actors",
        "tags",
        "plot_images",
    }
)


def register(context: PluginContext) -> PluginRegistration:
    settings = Settings.model_validate(dict(context.settings))
    rate_limiter = (
        RateLimiter(settings.min_request_interval_seconds)
        if is_aps_process()
        else None
    )
    source = Jav321MetadataSource(
        data_dir=context.data_dir,
        timeout_seconds=settings.timeout_seconds,
        i18n=context.i18n,
        rate_limiter=rate_limiter,
    )
    return PluginRegistration(
        plugin_id=PLUGIN_ID,
        display_name=DISPLAY_NAME,
        display_name_i18n=DISPLAY_NAME_I18N,
        version=VERSION,
        host_api_version=HOST_API_VERSION,
        test_movie_number="SSIS-001",
        extensions=(
            PluginExtension(
                key=METADATA_SOURCE_EXTENSION_KEY,
                data=PluginMetadataSource(
                    fetch_movie=source.fetch_movie,
                    fetch_metadata=source.fetch_metadata,
                    download_image=source.download_image,
                    supported_number_kinds=("standard", "other"),
                    provided_fields=PROVIDED_FIELDS,
                ),
            ),
        ),
    )
