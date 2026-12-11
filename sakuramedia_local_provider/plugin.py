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
    ConnectionHandle,
    JsonObject,
    LibraryHandle,
    LibraryMode,
    PreparedConnection,
    PreparedLibrary,
    PreparedLibraryConfig,
)
from src.scheduler.contracts import JobDefinition

from .cleanup import cleanup_empty_media_dirs
from .common import TranslatedErrors, normalize_root_path
from .qbittorrent import QbittorrentDownloadComponent
from .storage import LocalConnectionOperations, LocalStorageProvider
from .translations import Translator, text, text_map

PLUGIN_ID = "sakuramedia_local_provider"
DISPLAY_NAME = "本地存储与 qBittorrent"
DISPLAY_NAME_I18N = text_map("manifest.display_name")
VERSION = json.loads(
    (Path(__file__).resolve().parent / "manifest.json").read_text(encoding="utf-8")
)["version"]

_ALLOWED_CONNECTION_CONFIG_KEYS = frozenset({"allowed_root_path"})
_ALLOWED_LIBRARY_CONFIG_KEYS = frozenset({"media_root_path", "manual_import_root_path"})

CONNECTION_CONFIG_FIELDS = (
    ConfigField(
        key="allowed_root_path",
        label="允许访问根目录（可选）",
        input="path",
        required=False,
        description="留空允许访问容器内任意绝对路径；填写后，该连接下的目录浏览与扫描库均限定在此目录内。",
        hint="例如: /mnt",
    ),
)

LIBRARY_CONFIG_FIELDS = (
    ConfigField(
        key="media_root_path",
        label="媒体库路径",
        input="path",
        required=True,
        description="媒体文件导入后的最终存放目录，可点击选择目录或填写绝对路径。",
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
    connection_config_fields = CONNECTION_CONFIG_FIELDS
    connection_login = None
    managed_library_config_fields = LIBRARY_CONFIG_FIELDS
    library_config_fields = LIBRARY_CONFIG_FIELDS
    supports_external_scan = True
    supports_external_scan_sidecars = True
    external_scan_config_fields = ()
    playback_deliveries = ("proxy",)
    merged_playback_format = "mp4"
    supports_in_place_import = LocalStorageProvider.supports_in_place_import

    def __init__(self, *, data_dir: Path, i18n: object | None = None) -> None:
        self.data_dir = data_dir
        self.translations = Translator(i18n)
        self.downloads = QbittorrentDownloadComponent(data_dir=data_dir, i18n=i18n)

    def prepare_connection(
        self,
        *,
        submitted_config: JsonObject,
        previous: ConnectionHandle | None,
    ) -> PreparedConnection:
        del previous
        if not isinstance(submitted_config, dict):
            raise self._error("prepare_connection", "invalid_config", "storage.error.invalid_config")
        unknown = set(submitted_config) - _ALLOWED_CONNECTION_CONFIG_KEYS
        if unknown:
            raise self._error("prepare_connection", "invalid_config", "storage.error.invalid_config_fields")
        raw_root = submitted_config.get("allowed_root_path")
        if raw_root is None or (isinstance(raw_root, str) and not raw_root.strip()):
            return PreparedConnection(connection_config={}, account_key=None)
        try:
            normalized = str(normalize_root_path(raw_root))
        except (OSError, ValueError) as exc:
            raise self._error(
                "prepare_connection", "invalid_config", "storage.error.invalid_library_path"
            ) from exc
        return PreparedConnection(
            connection_config={"allowed_root_path": normalized}, account_key=None
        )

    def build_connection_ops(
        self, *, connection: ConnectionHandle
    ) -> LocalConnectionOperations:
        return LocalConnectionOperations(
            connection=connection, i18n=self.translations.i18n
        )

    def prepare_library(
        self,
        *,
        submitted_config: JsonObject,
        previous: LibraryHandle | None,
        connection: ConnectionHandle | None = None,
        library_mode: LibraryMode | None = None,
    ) -> PreparedLibrary | PreparedLibraryConfig:
        if not isinstance(submitted_config, dict):
            raise self._error("prepare_library", "invalid_config", "storage.error.invalid_config")
        if library_mode == "external_scan":
            return PreparedLibraryConfig(library_config=dict(submitted_config))
        unknown = set(submitted_config) - _ALLOWED_LIBRARY_CONFIG_KEYS
        if unknown:
            raise self._error(
                "prepare_library", "invalid_config", "storage.error.invalid_config_fields"
            )
        previous_config = (
            previous.effective_library_config
            if previous is not None and isinstance(previous.effective_library_config, dict)
            else {}
        )
        raw_media = submitted_config.get("media_root_path", previous_config.get("media_root_path"))
        raw_manual = submitted_config.get(
            "manual_import_root_path", previous_config.get("manual_import_root_path")
        )
        if not raw_media or not raw_manual:
            raise self._error(
                "prepare_library", "invalid_config", "storage.error.invalid_config_fields"
            )
        try:
            media_root = normalize_root_path(raw_media)
            manual_root = normalize_root_path(raw_manual)
            if connection is not None:
                raw_allowed = (connection.connection_config or {}).get("allowed_root_path")
                if isinstance(raw_allowed, str) and raw_allowed.strip():
                    allowed = normalize_root_path(raw_allowed)
                    media_root.relative_to(allowed)
                    manual_root.relative_to(allowed)
            config = {
                "media_root_path": str(media_root),
                "manual_import_root_path": str(manual_root),
            }
        except (OSError, ValueError) as exc:
            raise self._error(
                "prepare_library", "invalid_config", "storage.error.invalid_library_path"
            ) from exc
        if connection is not None or library_mode is not None:
            return PreparedLibraryConfig(library_config=config)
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
