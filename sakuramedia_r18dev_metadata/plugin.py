"""注册 R18.dev 离线元数据来源与数据集同步任务。"""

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

from .actor_sync import (
    R18DevActorIndex,
    R18DevActorMovieSource,
    R18DevActorStateStore,
    actor_state_path,
)
from .dataset import DatasetSyncService
from .jobs import build_jobs
from .plugin_paths import plugin_root
from .settings import Settings
from .source import R18DevMetadataSource
from .translations import text_map

PLUGIN_ID = "sakuramedia_r18dev_metadata"
DISPLAY_NAME = "R18.dev"
DISPLAY_NAME_I18N = text_map("manifest.display_name")
MANIFEST = json.loads(
    (plugin_root() / "manifest.json").read_text(encoding="utf-8")
)
VERSION = MANIFEST["version"]
# R18.dev 官方 dump 中日文简介为空（0%），留给其它源在多源拼接时补齐。
PROVIDED_FIELDS = ALL_METADATA_FIELDS - frozenset({"summary"})


def register(context: PluginContext) -> PluginRegistration:
    settings = Settings.model_validate(dict(context.settings))
    actor_index = R18DevActorIndex(
        data_dir=context.data_dir,
        i18n=context.i18n,
    )
    sync_service = DatasetSyncService(
        data_dir=context.data_dir,
        manifest_url=settings.dataset_manifest_url,
        mirror_url_prefix=settings.mirror_url_prefix,
        timeout_seconds=settings.timeout_seconds,
        download_timeout_seconds=settings.download_timeout_seconds,
        i18n=context.i18n,
    )
    source = R18DevMetadataSource(
        data_dir=context.data_dir,
        timeout_seconds=settings.timeout_seconds,
        i18n=context.i18n,
        language=settings.metadata_language,
        actor_index=actor_index,
    )
    actor_source = R18DevActorMovieSource(
        actor_index=actor_index,
        state_store=R18DevActorStateStore(actor_state_path(context.data_dir)),
    )
    return PluginRegistration(
        plugin_id=PLUGIN_ID,
        display_name=DISPLAY_NAME,
        display_name_i18n=DISPLAY_NAME_I18N,
        version=VERSION,
        host_api_version=HOST_API_VERSION,
        test_movie_number="SSIS-001",
        jobs=build_jobs(sync_service, actor_index=actor_index),
        extensions=(
            PluginExtension(
                key=METADATA_SOURCE_EXTENSION_KEY,
                data=PluginMetadataSource(
                    fetch_movie=source.fetch_movie,
                    fetch_metadata=source.fetch_metadata,
                    download_image=source.download_image,
                    fetch_actor_movies=actor_source.fetch_actor_movies,
                    supported_number_kinds=("standard",),
                    provided_fields=PROVIDED_FIELDS,
                ),
            ),
        ),
    )
