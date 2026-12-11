"""Register the AVMOO metadata source."""

from __future__ import annotations

import json

from src.plugins import (
    ALL_METADATA_FIELDS,
    HOST_API_VERSION,
    METADATA_SOURCE_EXTENSION_KEY,
    PluginContext,
    PluginExtension,
    PluginMetadataSource,
    PluginRegistration,
)

from .rate_limit import RateLimiter, is_aps_process
from .settings import Settings
from .source import AvmooMetadataSource
from .translations import text_map
from .plugin_paths import plugin_root

PLUGIN_ID = "sakuramedia_avmoo_metadata"
DISPLAY_NAME = "AVMOO"
DISPLAY_NAME_I18N = text_map("manifest.display_name")
MANIFEST = json.loads(
    (plugin_root() / "manifest.json").read_text(encoding="utf-8")
)
VERSION = MANIFEST["version"]


def register(context: PluginContext) -> PluginRegistration:
    settings = Settings.model_validate(dict(context.settings))
    rate_limiter = (
        RateLimiter(settings.min_request_interval_seconds)
        if is_aps_process()
        else None
    )
    source = AvmooMetadataSource(
        data_dir=context.data_dir,
        timeout_seconds=settings.timeout_seconds,
        i18n=context.i18n,
        language=settings.metadata_language,
        actor_movies_lookback_days=settings.actor_movies_lookback_days,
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
                    fetch_actor_movies=source.fetch_actor_movies,
                    supported_number_kinds=("standard",),
                    provided_fields=ALL_METADATA_FIELDS - frozenset({"summary"}),
                ),
            ),
        ),
    )
