"""注册 JavDB 评论来源。"""

from __future__ import annotations

import json

from src.plugins import (
    HOST_API_VERSION,
    REVIEWS_EXTENSION_KEY,
    PluginContext,
    PluginExtension,
    PluginMovieReviewSource,
    PluginRegistration,
)

from .client import JavdbClient
from .plugin_paths import plugin_root
from .reviews import JavdbReviewSource
from .settings import Settings
from .translations import text_map

PLUGIN_ID = "sakuramedia_javdb_comment"
DISPLAY_NAME = "SakuraMedia JavDB 评论"
DISPLAY_NAME_I18N = text_map("manifest.display_name")
MANIFEST = json.loads(
    (plugin_root() / "manifest.json").read_text(encoding="utf-8")
)
VERSION = MANIFEST["version"]


def register(context: PluginContext) -> PluginRegistration:
    settings = Settings.model_validate(dict(context.settings))
    client = JavdbClient(
        host=settings.host,
        username=settings.username,
        password=settings.password,
        data_dir=context.data_dir,
        timeout_seconds=settings.timeout_seconds,
        max_retries=settings.max_retries,
        i18n=context.i18n,
    )
    review_source = JavdbReviewSource(client=client)
    return PluginRegistration(
        plugin_id=PLUGIN_ID,
        display_name=DISPLAY_NAME,
        display_name_i18n=DISPLAY_NAME_I18N,
        version=VERSION,
        host_api_version=HOST_API_VERSION,
        test_movie_number="SSIS-001",
        extensions=(
            PluginExtension(
                key=REVIEWS_EXTENSION_KEY,
                data=PluginMovieReviewSource(
                    fetch_reviews=review_source.fetch_reviews
                ),
            ),
        ),
    )
