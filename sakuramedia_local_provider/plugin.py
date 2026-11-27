"""本地媒体存储与 qBittorrent 插件注册入口。"""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path

from src.plugins import (
    HOST_API_VERSION,
    PluginContext,
    PluginExtension,
    PluginRegistration,
)
from src.plugins.provider_protocol import (
    MEDIA_PROVIDER_EXTENSION_KEY,
    ConfigField,
    JsonObject,
    LibraryHandle,
    PreparedLibrary,
)
from src.scheduler.contracts import JobDefinition

from .cleanup import cleanup_empty_media_dirs
from .common import TranslatedErrors, normalize_root_path
from .plugin_paths import plugin_root
from .qbittorrent import QbittorrentDownloadComponent
from .storage import LocalStorageProvider
from .translations import Translator, text, text_map

PLUGIN_ID = "sakuramedia_local_provider"
DISPLAY_NAME = "本地存储与 qBittorrent"
DISPLAY_NAME_I18N = text_map("manifest.display_name")
VERSION = json.loads((plugin_root() / "manifest.json").read_text(encoding="utf-8"))["version"]

_ALLOWED_LIBRARY_CONFIG_KEYS = frozenset({"media_root_path", "manual_import_root_path"})

LIBRARY_CONFIG_FIELDS = (
    ConfigField(
        key="media_root_path",
        label="媒体库路径",
        input="path",
        required=True,
        description="媒体文件导入后的最终存放目录,填绝对路径",
        hint="例如: /mnt/media",
        label_i18n=text_map("settings.media_root_path.label"),
        description_i18n=text_map("settings.media_root_path.description"),
        hint_i18n=text_map("settings.media_root_path.hint"),
    ),
    ConfigField(
        key="manual_import_root_path",
        label="手动导入根目录",
        input="path",
        required=True,
        description="手动浏览和导入本地文件时使用的目录；用于导入已有媒体。",
        hint="/mnt",
        label_i18n=text_map("settings.manual_import_root_path.label"),
        description_i18n=text_map("settings.manual_import_root_path.description"),
        hint_i18n=text_map("settings.manual_import_root_path.hint"),
    ),
)


class LocalMediaProviderBundle(TranslatedErrors):
    provider_key = "local"
    display_name = DISPLAY_NAME
    display_name_i18n = DISPLAY_NAME_I18N
    library_config_fields = LIBRARY_CONFIG_FIELDS
    playback_deliveries = ("proxy",)
    merged_playback_format = "mp4"
    supports_in_place_import = LocalStorageProvider.supports_in_place_import

    def __init__(self, *, data_dir: Path, i18n: object | None = None) -> None:
        self.data_dir = data_dir
        self.translations = Translator(i18n)
        self.downloads = QbittorrentDownloadComponent(data_dir=data_dir, i18n=i18n)

    def prepare_library(
        self,
        *,
        submitted_config: JsonObject,
        previous: LibraryHandle | None,
    ) -> PreparedLibrary:
        del previous
        if not isinstance(submitted_config, dict):
            raise self._error("prepare_library", "invalid_config", "storage.error.invalid_config")
        if set(submitted_config) != _ALLOWED_LIBRARY_CONFIG_KEYS:
            raise self._error(
                "prepare_library", "invalid_config", "storage.error.invalid_config_fields"
            )
        try:
            config = {
                "media_root_path": str(normalize_root_path(submitted_config["media_root_path"])),
                "manual_import_root_path": str(
                    normalize_root_path(submitted_config["manual_import_root_path"])
                ),
            }
        except (OSError, ValueError) as exc:
            raise self._error(
                "prepare_library", "invalid_config", "storage.error.invalid_library_path"
            ) from exc
        return PreparedLibrary(provider_config=config, account_key=None)

    def build_storage(self, *, library: LibraryHandle) -> LocalStorageProvider:
        return LocalStorageProvider(
            library=library,
            data_dir=self.data_dir,
            i18n=self.translations.i18n,
        )


def register(context: PluginContext) -> PluginRegistration:
    """声明本地存储 Provider 与空目录清理任务，注册期不触碰任何媒体库目录。"""
    bundle = LocalMediaProviderBundle(data_dir=context.data_dir, i18n=context.i18n)

    return PluginRegistration(
        plugin_id=PLUGIN_ID,
        display_name=DISPLAY_NAME,
        display_name_i18n=DISPLAY_NAME_I18N,
        version=VERSION,
        host_api_version=HOST_API_VERSION,
        jobs=(
            JobDefinition(
                task_key="sakuramedia_local_cleanup_empty_media_dirs",
                log_name="local-cleanup-empty-media-dirs",
                cli_name="local-cleanup-empty-media-dirs",
                cli_help=text("jobs.cleanup_empty_media_dirs.cli_help"),
                cli_help_i18n=text_map("jobs.cleanup_empty_media_dirs.cli_help"),
                manual_only=True,
                handler=partial(cleanup_empty_media_dirs, i18n=context.i18n),
            ),
        ),
        extensions=(PluginExtension(key=MEDIA_PROVIDER_EXTENSION_KEY, data=bundle),),
    )
