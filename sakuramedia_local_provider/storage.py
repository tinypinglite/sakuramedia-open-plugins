"""本地文件系统存储 Provider 实现。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import secrets
import shutil
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Literal

from starlette.responses import Response, StreamingResponse

from src.plugins.provider_protocol import (
    BrowseEntry,
    BrowsePage,
    ClipArtifact,
    ConnectionHandle,
    ExternalScanEntry,
    ExternalScanEntryKind,
    ImportFile,
    ImportFileContent,
    ImportPlacement,
    IndexedExternalMedia,
    JsonObject,
    LibraryHandle,
    MediaHandle,
    MediaTransferSource,
    PlaybackContext,
    ProviderDiagnosticCheck,
    ProviderDiagnosticReport,
    ProviderOperationError,
    ScanProgressCallback,
    ScanRootSpec,
    StagedMedia,
    StorageSpaceUsage,
    ThumbnailGeneration,
)
try:
    from src.plugins.provider_protocol import (
        LocalFilePlaybackSource,
        PlaybackLanePolicy,
    )
except ImportError:
    LocalFilePlaybackSource = None  # type: ignore[assignment,misc]
    PlaybackLanePolicy = None  # type: ignore[assignment,misc]
from src.service.playback import media_metadata_probe_service

from .common import (
    DOWNLOAD_SOURCE_REF_KIND,
    EXTERNAL_MEDIA_REF_KIND,
    EXTERNAL_SCAN_ROOT_REF_KIND,
    EXTERNAL_SIDECAR_REF_KIND,
    IN_PLACE_MEDIA_REF_KIND,
    LOCAL_REF_VERSION,
    MANUAL_SOURCE_REF_KIND,
    MEDIA_REF_KIND,
    FileIdentity,
    TranslatedErrors,
    ensure_under,
    external_entry_ref,
    external_media_ref,
    external_scan_root_ref,
    in_place_ref,
    is_external_media_ref,
    is_in_place_ref,
    is_strict_int,
    manual_source_ref,
    media_ref,
    normalize_root_path,
    parse_byte_range,
    paths_overlap,
    posix_relative,
    reject_symlink_components,
    relative_parts,
)
from .media_ops import (
    compute_sampled_file_hash,
    generate_video_thumbnails,
    remux_video_clip,
)
from .merged_playback import Mp4MergeError, build_layout, merged_range_requests_response
from .transfer import (
    _gcid_block_size,
    _LocalTransferReader,
    _LocalTransferSource,
    _read_transfer_content_hashes,
    open_local_transfer_source,
)
from .translations import Translator

logger = logging.getLogger(__name__)

_IN_PLACE_RECEIPT_KIND = "local_in_place_import"
_IMPORT_FILE_RECEIPT_KIND = "local_import_file"
_OPERATION_KIND = "local_import"
_STATE_PREPARING = "preparing"
_STATE_STAGED = "staged"
_STATE_FINALIZED = "finalized"
_STATE_ABORTED = "aborted"
_VALID_STATES = frozenset({_STATE_PREPARING, _STATE_STAGED, _STATE_FINALIZED, _STATE_ABORTED})
_TERMINAL_STATES = frozenset({_STATE_FINALIZED, _STATE_ABORTED})
_JOURNAL_RETENTION_SECONDS = 7 * 24 * 60 * 60
_JOURNAL_PRUNE_INTERVAL_SECONDS = 3600
_PLAYBACK_CHUNK_SIZE = 1024 * 1024
_LOCAL_PLAYBACK_LANE_POLICY = (
    PlaybackLanePolicy(
        max_concurrent_requests=2,
        video_slice_bytes=16 * 1024 * 1024,
        audio_slice_bytes=2 * 1024 * 1024,
        cache_capacity_bytes=32 * 1024 * 1024,
        graceful_drain_seconds=0.08,
    )
    if PlaybackLanePolicy is not None
    else None
)

_VIDEO_SUFFIXES = frozenset(
    {
        ".3gp", ".avi", ".f4v", ".flv", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4",
        ".mpeg", ".mpg", ".mts", ".ogv", ".rm", ".rmvb", ".ts", ".webm", ".wmv",
    }
)
_SUBTITLE_SUFFIXES = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub"})
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"})
_SKIPPED_SYSTEM_DIR_NAMES = frozenset(
    {"@eaDir", "#recycle", ".@__thumb", "$RECYCLE.BIN", "System Volume Information"}
)
_SKIPPED_ROOT_PSEUDO_DIRS = frozenset({"proc", "sys", "dev", "run"})

_last_journal_prune_at: float = float("-inf")


def _is_video(name: str) -> bool:
    return Path(name).suffix.lower() in _VIDEO_SUFFIXES


def _classify_scan_kind(name: str) -> ExternalScanEntryKind:
    if name.startswith("._"):
        return "other"
    suffix = Path(name).suffix.lower()
    if suffix in _VIDEO_SUFFIXES:
        return "video"
    if suffix in _SUBTITLE_SUFFIXES:
        return "subtitle"
    if suffix == ".nfo":
        return "nfo"
    if suffix in _IMAGE_SUFFIXES:
        return "image"
    return "other"


class LocalConnectionOperations(TranslatedErrors):
    """本地存储连接级操作：目录树浏览、空间统计与连通性诊断。"""

    def __init__(
        self, *, connection: ConnectionHandle, i18n: object | None = None
    ) -> None:
        self.translations = Translator(i18n)
        self.connection = connection
        raw_allowed = (connection.connection_config or {}).get("allowed_root_path")
        self.allowed_root: Path | None = None
        if isinstance(raw_allowed, str) and raw_allowed.strip():
            try:
                self.allowed_root = normalize_root_path(raw_allowed)
            except (ValueError, OSError) as exc:
                raise self._error(
                    "build_connection_ops", "invalid_config", "storage.error.invalid_library_path"
                ) from exc

    def _resolve_browse_dir(self, parent_ref: JsonObject | None) -> Path:
        base = self.allowed_root or Path("/")
        if parent_ref is None:
            return base
        if not isinstance(parent_ref, dict):
            raise self._error("browse", "source_not_found", "storage.error.invalid_source")
        raw_path = parent_ref.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise self._error("browse", "source_not_found", "storage.error.invalid_source")
        try:
            target = normalize_root_path(raw_path)
            if self.allowed_root is not None:
                target.relative_to(self.allowed_root)
            reject_symlink_components(target)
        except (ValueError, OSError) as exc:
            raise self._error("browse", "source_not_found", "storage.error.invalid_source") from exc
        if not target.is_dir():
            raise self._error("browse", "source_not_found", "storage.error.invalid_source")
        return target

    def browse(
        self, *, parent_ref: JsonObject | None, cursor: str | None, limit: int
    ) -> BrowsePage:
        target = self._resolve_browse_dir(parent_ref)
        offset = 0
        if cursor is not None:
            try:
                offset = int(cursor)
            except ValueError as exc:
                raise self._error("browse", "invalid_config", "storage.error.invalid_cursor") from exc
            if offset < 0:
                raise self._error("browse", "invalid_config", "storage.error.invalid_cursor")
        try:
            children = sorted(
                target.iterdir(),
                key=lambda item: (item.name.casefold(), item.name),
            )
        except OSError as exc:
            raise self._error(
                "browse", "unavailable", "storage.error.browse_failed", retryable=True
            ) from exc
        entries: list[BrowseEntry] = []
        is_fs_root = target == Path("/")
        for child in children:
            if is_fs_root and child.name in _SKIPPED_ROOT_PSEUDO_DIRS:
                continue
            if child.name in _SKIPPED_SYSTEM_DIR_NAMES or child.name.startswith(".Trash"):
                continue
            try:
                st = child.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                entries.append(
                    BrowseEntry(
                        source_ref=external_scan_root_ref(str(child)),
                        name=child.name,
                        entry_type="directory",
                        size_bytes=None,
                        modified_at=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
                        is_video=False,
                    )
                )
            elif stat.S_ISREG(st.st_mode):
                entries.append(
                    BrowseEntry(
                        source_ref=external_entry_ref(str(target), child.name),
                        name=child.name,
                        entry_type="file",
                        size_bytes=st.st_size,
                        modified_at=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
                        is_video=_is_video(child.name),
                    )
                )
        entries.sort(key=lambda e: (0 if e.entry_type == "directory" else 1, e.name.casefold()))
        page_items = tuple(entries[offset : offset + limit])
        next_cursor = str(offset + limit) if offset + limit < len(entries) else None
        return BrowsePage(entries=page_items, next_cursor=next_cursor)

    def get_space_usage(self) -> StorageSpaceUsage | None:
        target = self.allowed_root
        if target is None or not target.exists():
            return None
        try:
            usage = shutil.disk_usage(target)
        except OSError:
            return None
        return StorageSpaceUsage(usage.total, usage.used, usage.free)

    def test_connection(self) -> ProviderDiagnosticReport:
        if self.allowed_root is None:
            return ProviderDiagnosticReport(
                status="ok",
                checks=(
                    ProviderDiagnosticCheck(
                        key="root",
                        status="ok",
                        code="ok",
                        message="本地存储连接正常（未限制根目录）",
                    ),
                ),
            )
        if not self.allowed_root.is_dir():
            return ProviderDiagnosticReport(
                status="failed",
                checks=(
                    ProviderDiagnosticCheck(
                        key="root",
                        status="failed",
                        code="source_not_found",
                        message=f"本地根目录不存在：{self.allowed_root}",
                    ),
                ),
            )
        return ProviderDiagnosticReport(
            status="ok",
            checks=(
                ProviderDiagnosticCheck(
                    key="root",
                    status="ok",
                    code="ok",
                    message=f"本地根目录可访问：{self.allowed_root}",
                ),
            ),
        )


def _log_skipped_entry(
    operation: str, path: Path, relative_path: str | None, exc: BaseException
) -> None:
    logger.warning(
        "local import %s entry skipped path=%s relative_path=%r errno=%r error_type=%s error=%s",
        operation,
        path,
        relative_path,
        getattr(exc, "errno", None),
        type(exc).__name__,
        exc,
    )


def _operation_directory(operation_key: object) -> str:
    if not isinstance(operation_key, str) or not operation_key.strip():
        raise ValueError("invalid operation key")
    parts = relative_parts(operation_key)
    if len(parts) != 1:
        raise ValueError("unsafe operation key")
    return parts[0]


def _placement_parts(placement: ImportPlacement) -> tuple[str, ...]:
    parts = relative_parts(placement.relative_path)
    if parts[0] == "jav" and len(parts) == 3:
        return parts
    if parts[0] == "videos" and len(parts) == 2:
        return parts
    raise ValueError("invalid placement")


def _probe_media_file(file_path: Path) -> Any:
    """兼容新后端模块函数 ``probe_file`` 与老后端 ``MediaMetadataProbeService.probe_file``。"""
    probe_file = getattr(media_metadata_probe_service, "probe_file", None)
    if callable(probe_file):
        return probe_file(file_path)
    probe_service = getattr(media_metadata_probe_service, "MediaMetadataProbeService", None)
    legacy_probe_file = getattr(probe_service, "probe_file", None)
    if callable(legacy_probe_file):
        return legacy_probe_file(file_path)
    raise ImportError(
        "src.service.playback.media_metadata_probe_service 缺少 probe_file 与 MediaMetadataProbeService"
    )


@dataclass(frozen=True)
class _ImportJournal:
    """已校验的本地导入操作日志。"""

    operation_key: str
    token: str
    state: str
    source_ref: JsonObject
    source_relative_path: str
    placement_relative_path: str
    target_relative_path: str
    temp_relative_path: str
    source_disposition: str
    source_identity: FileIdentity
    target_identity: FileIdentity | None
    target_path: Path
    temp_path: Path

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": LOCAL_REF_VERSION,
            "kind": _OPERATION_KIND,
            "operation_key": self.operation_key,
            "token": self.token,
            "source_relative_path": self.source_relative_path,
            "source_ref": self.source_ref,
            "placement_relative_path": self.placement_relative_path,
            "target_relative_path": self.target_relative_path,
            "temp_relative_path": self.temp_relative_path,
            "source_disposition": self.source_disposition,
            **self.source_identity.to_dict(prefix="source_"),
            "state": self.state,
        }
        if self.target_identity is not None:
            payload.update(self.target_identity.to_dict(prefix="target_"))
        return payload

    def matches_request(
        self,
        *,
        source_relative: str,
        source_ref: JsonObject,
        placement_relative: str,
        target_relative: str,
        source_disposition: str,
    ) -> bool:
        return (
            self.source_relative_path == source_relative
            and self.source_ref == source_ref
            and self.placement_relative_path == placement_relative
            and self.target_relative_path == target_relative
            and self.source_disposition == source_disposition
        )


class LocalStorageProvider(TranslatedErrors):
    """本地文件系统存储 Provider。构造期不写盘建目录，仅在写入操作时按需创建。"""

    supports_in_place_import = True

    def __init__(
        self, *, library: LibraryHandle, data_dir: Path, i18n: object | None = None
    ) -> None:
        self.translations = Translator(i18n)
        self.library = library
        self.library_mode = getattr(library, "library_mode", "managed")
        conn_cfg = library.effective_connection_config
        lib_cfg = library.effective_library_config
        if not isinstance(lib_cfg, dict):
            raise self._error("build_storage", "invalid_config", "storage.error.invalid_config")
        self.allowed_root: Path | None = None
        raw_allowed = conn_cfg.get("allowed_root_path") if isinstance(conn_cfg, dict) else None
        if isinstance(raw_allowed, str) and raw_allowed.strip():
            try:
                self.allowed_root = normalize_root_path(raw_allowed)
            except (ValueError, OSError) as exc:
                raise self._error(
                    "build_storage", "invalid_config", "storage.error.invalid_library_path"
                ) from exc
        try:
            self.data_dir = normalize_root_path(str(data_dir))
            self.operation_dir = self.data_dir / "operations"
            reject_symlink_components(self.operation_dir, include_leaf=False)
            if self.library_mode == "external_scan":
                self.media_root = self.allowed_root or self.data_dir
                self.manual_import_root = self.allowed_root or self.data_dir
            else:
                self.media_root = normalize_root_path(lib_cfg.get("media_root_path"))
                self.manual_import_root = normalize_root_path(
                    lib_cfg.get("manual_import_root_path")
                )
        except (ValueError, OSError) as exc:
            raise self._error(
                "build_storage", "invalid_config", "storage.error.invalid_library_path"
            ) from exc

    # ------------------------------------------------------------------
    # 外部只读扫描原语（StorageExternalScanProvider）
    # ------------------------------------------------------------------

    def _resolve_external_root(self, root_ref: JsonObject, *, operation: str) -> Path:
        if not isinstance(root_ref, dict):
            raise self._error(operation, "source_not_found", "storage.error.invalid_source")
        raw_path = root_ref.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise self._error(operation, "source_not_found", "storage.error.invalid_source")
        try:
            target = normalize_root_path(raw_path)
            if self.allowed_root is not None:
                target.relative_to(self.allowed_root)
            reject_symlink_components(target)
        except (ValueError, OSError) as exc:
            raise self._error(operation, "invalid_config", "storage.error.invalid_library_path") from exc
        return target

    def validate_scan_roots(
        self, *, scan_roots: tuple[ScanRootSpec, ...]
    ) -> tuple[ScanRootSpec, ...]:
        op = "validate_scan_roots"
        resolved_paths: list[Path] = []
        normalized: list[ScanRootSpec] = []
        for spec in scan_roots:
            target = self._resolve_external_root(spec.root_ref, operation=op)
            if target == target.parent:
                raise self._error(op, "invalid_config", "storage.error.invalid_library_path")
            if not target.is_dir():
                raise self._error(op, "source_not_found", "storage.error.invalid_library_path")
            for existing in resolved_paths:
                if paths_overlap(existing, target):
                    raise self._error(op, "invalid_config", "storage.error.invalid_library_path")
            resolved_paths.append(target)
            normalized.append(
                ScanRootSpec(
                    root_key=spec.root_key,
                    root_ref=external_scan_root_ref(str(target)),
                    display_path=str(target),
                )
            )
        return tuple(normalized)

    def check_scan_root_available(self, *, root_ref: JsonObject) -> None:
        op = "check_scan_root_available"
        target = self._resolve_external_root(root_ref, operation=op)
        if not target.is_dir():
            raise self._error(op, "source_not_found", "storage.error.invalid_source")
        try:
            next(target.iterdir(), None)
        except OSError as exc:
            raise self._error(op, "unavailable", "storage.error.browse_failed", retryable=True) from exc

    @staticmethod
    def _is_skipped_scan_entry(path: Path) -> bool:
        return (
            path.name in _SKIPPED_SYSTEM_DIR_NAMES
            or path.name.startswith(".Trash")
            or (path.parent == Path("/") and path.name in _SKIPPED_ROOT_PSEUDO_DIRS)
        )

    @staticmethod
    def _build_external_scan_entry(
        path: Path,
        st: os.stat_result,
        *,
        root: Path,
        root_str: str,
        image_only: bool = False,
    ) -> ExternalScanEntry | None:
        kind = _classify_scan_kind(path.name)
        if kind == "other" or (image_only and kind != "image"):
            return None
        rel = posix_relative(path, root)
        return ExternalScanEntry(
            source_ref=external_entry_ref(root_str, rel),
            relative_path=rel,
            name=path.name,
            kind=kind,
            size_bytes=st.st_size,
            modified_at=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
            external_file_id=f"{st.st_dev}:{st.st_ino}",
        )

    def _resolve_external_ref_target(
        self,
        ref: JsonObject,
        *,
        allowed_kinds: set[str],
        operation: str,
    ) -> tuple[Path, Path, str]:
        if (
            not isinstance(ref, dict)
            or ref.get("version") != LOCAL_REF_VERSION
            or ref.get("kind") not in allowed_kinds
        ):
            raise self._error(operation, "source_not_found", "storage.error.invalid_source")
        raw_root = ref.get("root_path")
        raw_rel = ref.get("relative_path")
        if not isinstance(raw_root, str) or not isinstance(raw_rel, str):
            raise self._error(operation, "source_not_found", "storage.error.invalid_source")
        try:
            root = normalize_root_path(raw_root)
            if self.allowed_root is not None:
                root.relative_to(self.allowed_root)
            parts = relative_parts(raw_rel)
            rel = "/".join(parts)
            target = root.joinpath(*parts)
            ensure_under(target, root)
        except (ValueError, OSError) as exc:
            raise self._error(operation, "source_not_found", "storage.error.invalid_source") from exc
        return target, root, rel

    def scan_external_root(
        self,
        *,
        root_ref: JsonObject,
        progress_callback: ScanProgressCallback | None = None,
    ) -> tuple[ExternalScanEntry, ...]:
        op = "scan_external_root"
        root = self._resolve_external_root(root_ref, operation=op)
        if not root.is_dir():
            raise self._error(op, "source_not_found", "storage.error.invalid_source")
        root_str = str(root)
        results: list[ExternalScanEntry] = []
        stack: list[Path] = []
        try:
            stack.extend(root.iterdir())
        except OSError as exc:
            raise self._error(op, "unavailable", "storage.error.browse_failed", retryable=True) from exc

        scanned = 0
        while stack:
            current = stack.pop()
            if self._is_skipped_scan_entry(current):
                continue
            try:
                st = current.stat(follow_symlinks=False)
            except OSError as exc:
                _log_skipped_entry(op, current, posix_relative(current, root), exc)
                continue
            if stat.S_ISDIR(st.st_mode):
                try:
                    stack.extend(current.iterdir())
                except OSError as exc:
                    _log_skipped_entry(op, current, posix_relative(current, root), exc)
            elif stat.S_ISREG(st.st_mode):
                entry = self._build_external_scan_entry(
                    current, st, root=root, root_str=root_str
                )
                if entry is None:
                    continue
                scanned += 1
                results.append(entry)
                if progress_callback is not None and scanned % 200 == 0:
                    progress_callback({"current": scanned, "total": 0, "text": f"已扫描 {scanned} 个本地文件"})
        results.sort(key=lambda item: (item.relative_path.casefold(), item.relative_path))
        return tuple(results)

    def scan_external_media_directory(
        self, *, media: MediaHandle
    ) -> tuple[ExternalScanEntry, ...]:
        """仅单层扫描外部媒体所在父目录及其 extrafanart 子目录，不递归其他子目录。"""
        op = "scan_external_media_directory"
        target, root, _rel = self._resolve_external_ref_target(
            media.storage_ref,
            allowed_kinds={EXTERNAL_MEDIA_REF_KIND},
            operation=op,
        )
        parent_dir = target.parent
        try:
            if parent_dir != root:
                ensure_under(parent_dir, root)
            reject_symlink_components(parent_dir)
        except (ValueError, OSError) as exc:
            raise self._error(op, "source_not_found", "storage.error.invalid_source") from exc
        if not parent_dir.is_dir():
            raise self._error(op, "source_not_found", "storage.error.invalid_source")

        root_str = str(root)
        results: list[ExternalScanEntry] = []
        try:
            children = list(parent_dir.iterdir())
        except OSError as exc:
            raise self._error(op, "unavailable", "storage.error.browse_failed", retryable=True) from exc

        for child in children:
            if self._is_skipped_scan_entry(child):
                continue
            try:
                st = child.stat(follow_symlinks=False)
            except OSError as exc:
                _log_skipped_entry(op, child, posix_relative(child, root), exc)
                continue
            if stat.S_ISREG(st.st_mode):
                entry = self._build_external_scan_entry(
                    child, st, root=root, root_str=root_str
                )
                if entry is not None:
                    results.append(entry)
            elif stat.S_ISDIR(st.st_mode) and child.name.casefold() == "extrafanart":
                try:
                    extra_children = list(child.iterdir())
                except OSError as exc:
                    _log_skipped_entry(op, child, posix_relative(child, root), exc)
                    continue
                for extra in extra_children:
                    try:
                        extra_st = extra.stat(follow_symlinks=False)
                    except OSError as exc:
                        _log_skipped_entry(op, extra, posix_relative(extra, root), exc)
                        continue
                    if stat.S_ISREG(extra_st.st_mode):
                        extra_entry = self._build_external_scan_entry(
                            extra, extra_st, root=root, root_str=root_str, image_only=True
                        )
                        if extra_entry is not None:
                            results.append(extra_entry)

        results.sort(key=lambda item: (item.relative_path.casefold(), item.relative_path))
        return tuple(results)

    def index_external_media(
        self, *, entry: ExternalScanEntry, probe_metadata: bool = True
    ) -> IndexedExternalMedia:
        op = "index_external_media"
        path, root_str, rel, identity = self._resolve_external_entry_ref(
            entry.source_ref, operation=op
        )
        duration_seconds: int | None = None
        resolution: str | None = None
        video_info: JsonObject | None = None
        if probe_metadata:
            try:
                probed = _probe_media_file(path)
                if probed is not None:
                    duration_seconds = getattr(probed, "duration_seconds", None)
                    resolution = getattr(probed, "resolution", None)
                    video_info = getattr(probed, "video_info", None)
            except Exception as exc:
                logger.warning("Local external media probe failed path=%s detail=%s", path, exc)
        return IndexedExternalMedia(
            storage_ref=external_media_ref(root_str, rel, identity),
            size_bytes=identity.size,
            duration_seconds=duration_seconds,
            video_info=video_info,
            resolution=resolution,
            external_file_id=f"{identity.dev}:{identity.ino}",
        )

    def read_sidecar_bytes(self, *, source_ref: JsonObject, max_bytes: int) -> bytes:
        op = "read_sidecar_bytes"
        path, _, _, identity = self._resolve_external_entry_ref(source_ref, operation=op)
        if identity.size > max_bytes:
            raise self._error(op, "unsupported", "storage.error.import_file_too_large")
        try:
            with path.open("rb") as handle:
                data = handle.read(max_bytes + 1)
        except OSError as exc:
            raise self._error(op, "unavailable", "storage.error.import_source_read_failed", retryable=True) from exc
        if len(data) > max_bytes:
            raise self._error(op, "unsupported", "storage.error.import_file_too_large")
        return data

    def _resolve_external_entry_ref(
        self, ref: JsonObject, *, operation: str
    ) -> tuple[Path, str, str, FileIdentity]:
        target, root, rel = self._resolve_external_ref_target(
            ref,
            allowed_kinds={EXTERNAL_SIDECAR_REF_KIND, EXTERNAL_MEDIA_REF_KIND},
            operation=operation,
        )
        try:
            reject_symlink_components(target)
            identity = FileIdentity.from_path(target)
        except (ValueError, OSError) as exc:
            raise self._error(operation, "source_not_found", "storage.error.invalid_source") from exc
        return target, str(root), rel, identity

    # ------------------------------------------------------------------
    # 空间查询与有效性对账
    # ------------------------------------------------------------------

    def get_space_usage(self) -> StorageSpaceUsage | None:
        target: Path | None = self.media_root
        if self.library_mode == "external_scan" and self.allowed_root is None:
            target = None
            raw_roots = (self.library.effective_library_config or {}).get("scan_roots")
            if isinstance(raw_roots, list):
                for item in raw_roots:
                    if not isinstance(item, dict):
                        continue
                    root_ref = item.get("root_ref")
                    if isinstance(root_ref, dict) and isinstance(root_ref.get("path"), str):
                        try:
                            candidate = normalize_root_path(root_ref["path"])
                            if candidate.exists():
                                target = candidate
                                break
                        except (ValueError, OSError):
                            continue
            if target is None:
                return None
        try:
            reject_symlink_components(target)
            usage = shutil.disk_usage(target)
        except (OSError, ValueError) as exc:
            raise self._error(
                "get_space_usage", "unavailable", "storage.error.space_usage_failed", retryable=True
            ) from exc
        return StorageSpaceUsage(usage.total, usage.used, usage.free)

    def _walk_regular_files(
        self, root: Path, *, operation: str, root_error_key: str
    ) -> Iterator[tuple[str, os.stat_result]]:
        """非递归安全遍历常规文件：不跟随符号链接，单个子条目异常记日志跳过。"""
        try:
            reject_symlink_components(root)
            stack = list(root.iterdir())
        except (OSError, ValueError) as exc:
            raise self._error(operation, "unavailable", root_error_key, retryable=True) from exc

        while stack:
            current = stack.pop()
            try:
                st = current.stat(follow_symlinks=False)
            except OSError as exc:
                _log_skipped_entry(operation, current, posix_relative(current, root), exc)
                continue
            if stat.S_ISDIR(st.st_mode):
                try:
                    stack.extend(current.iterdir())
                except OSError as exc:
                    _log_skipped_entry(operation, current, posix_relative(current, root), exc)
            elif stat.S_ISREG(st.st_mode):
                yield posix_relative(current, root), st

    def scan_managed_media_ref_keys(self) -> set[str]:
        op = "scan_managed_media_ref_keys"
        keys = {
            rel
            for rel, _ in self._walk_regular_files(
                self.media_root,
                operation=op,
                root_error_key="storage.error.media_directory_read_failed",
            )
        }
        for rel, st in self._walk_regular_files(
            self.manual_import_root,
            operation=op,
            root_error_key="storage.error.import_directory_read_failed",
        ):
            keys.add(self._in_place_key(rel, FileIdentity.from_stat(st)))
        return keys

    @staticmethod
    def _in_place_key(relative_path: str, identity: FileIdentity) -> str:
        return (
            f"in_place:{relative_path}:{identity.dev}:{identity.ino}:"
            f"{identity.size}:{identity.mtime_ns}"
        )

    def managed_media_ref_key(self, *, media_ref: JsonObject) -> str:
        op = "managed_media_ref_key"
        if (
            not isinstance(media_ref, dict)
            or media_ref.get("version") != LOCAL_REF_VERSION
            or media_ref.get("kind") not in {MEDIA_REF_KIND, IN_PLACE_MEDIA_REF_KIND}
        ):
            raise self._error(op, "source_not_found", "storage.error.invalid_media_ref")
        try:
            relative = "/".join(relative_parts(media_ref.get("relative_path")))
        except ValueError as exc:
            raise self._error(op, "source_not_found", "storage.error.invalid_media_ref") from exc
        if media_ref["kind"] == MEDIA_REF_KIND:
            return relative
        return self._in_place_key(relative, self._identity_from_ref(media_ref, operation=op))

    # ------------------------------------------------------------------
    # Ref 解析与路径校验
    # ------------------------------------------------------------------

    def _identity_from_ref(self, ref: object, *, operation: str) -> FileIdentity:
        if not isinstance(ref, dict):
            raise self._error(operation, "source_not_found", "storage.error.invalid_media_ref")
        try:
            return FileIdentity.from_mapping(ref)
        except ValueError as exc:
            raise self._error(operation, "source_not_found", "storage.error.invalid_media_ref") from exc

    def _path_from_ref(
        self,
        ref: object,
        *,
        root: Path,
        operation: str,
        require_file: bool | None = None,
        expected_kind: str = MEDIA_REF_KIND,
    ) -> tuple[Path, str]:
        if (
            not isinstance(ref, dict)
            or ref.get("version") != LOCAL_REF_VERSION
            or ref.get("kind") != expected_kind
        ):
            raise self._error(operation, "source_not_found", "storage.error.invalid_ref")
        try:
            parts = relative_parts(ref.get("relative_path"), allow_empty=True)
            path = root.joinpath(*parts)
            reject_symlink_components(path)
            ensure_under(path.resolve(strict=False), root.resolve(strict=False))
        except (ValueError, OSError) as exc:
            raise self._error(operation, "source_not_found", "storage.error.ref_inaccessible") from exc
        if require_file is True and not path.is_file():
            raise self._error(operation, "source_not_found", "storage.error.media_not_found")
        if require_file is False and not path.is_dir():
            raise self._error(operation, "source_not_found", "storage.error.directory_not_found")
        return path, "/".join(parts)

    def _source_root_for_ref(self, source_ref: object, *, operation: str) -> tuple[Path, str]:
        if not isinstance(source_ref, dict) or source_ref.get("version") != LOCAL_REF_VERSION:
            raise self._error(operation, "source_not_found", "storage.error.invalid_import_ref")
        kind = source_ref.get("kind")
        if kind == MANUAL_SOURCE_REF_KIND:
            return self.manual_import_root, MANUAL_SOURCE_REF_KIND
        if kind == DOWNLOAD_SOURCE_REF_KIND:
            try:
                return normalize_root_path(source_ref.get("root_path")), DOWNLOAD_SOURCE_REF_KIND
            except (OSError, ValueError) as exc:
                raise self._error(
                    operation, "source_not_found", "storage.error.invalid_download_root"
                ) from exc
        raise self._error(operation, "source_not_found", "storage.error.invalid_import_ref")

    def _resolve_receipt_source(
        self,
        receipt: dict[str, Any],
        *,
        operation: str,
        invalid_key: str,
        manual_only: bool = False,
    ) -> tuple[Path, FileIdentity]:
        source_ref = receipt.get("source_ref")
        source_root, source_kind = self._source_root_for_ref(source_ref, operation=operation)
        if manual_only and source_kind != MANUAL_SOURCE_REF_KIND:
            raise self._error(operation, "source_not_found", invalid_key)
        path, relative = self._path_from_ref(
            source_ref, root=source_root, operation=operation, require_file=True, expected_kind=source_kind
        )
        if receipt.get("source_relative_path") != relative:
            raise self._error(operation, "source_not_found", invalid_key)
        try:
            identity = FileIdentity.from_mapping(receipt)
        except ValueError as exc:
            raise self._error(operation, "source_not_found", invalid_key) from exc
        return path, identity

    @staticmethod
    def _source_ref_with_relative(source_ref: JsonObject, relative_path: str) -> JsonObject:
        result: JsonObject = {
            "version": source_ref["version"],
            "kind": source_ref["kind"],
            "relative_path": relative_path,
        }
        if source_ref["kind"] == DOWNLOAD_SOURCE_REF_KIND:
            result["root_path"] = source_ref["root_path"]
        return result

    def _media_path(self, media: MediaHandle, *, operation: str) -> Path:
        if is_external_media_ref(media.storage_ref):
            path, _, _, _ = self._resolve_external_entry_ref(
                media.storage_ref, operation=operation
            )
            return path
        if is_in_place_ref(media.storage_ref):
            path, _ = self._path_from_ref(
                media.storage_ref,
                root=self.manual_import_root,
                operation=operation,
                require_file=True,
                expected_kind=IN_PLACE_MEDIA_REF_KIND,
            )
            if not self._identity_from_ref(media.storage_ref, operation=operation).matches_path(path):
                raise self._error(operation, "source_not_found", "storage.error.media_changed")
            return path
        path, _ = self._path_from_ref(
            media.storage_ref,
            root=self.media_root,
            operation=operation,
            require_file=True,
            expected_kind=MEDIA_REF_KIND,
        )
        return path

    def _source_for(self, source: ImportFile) -> tuple[Path, str, FileIdentity]:
        op = "stage_import_file"
        source_root, source_kind = self._source_root_for_ref(source.source_ref, operation=op)
        path, relative = self._path_from_ref(
            source.source_ref, root=source_root, operation=op, require_file=True, expected_kind=source_kind
        )
        try:
            source_parts = relative_parts(source.relative_path)
        except ValueError as exc:
            raise self._error(op, "source_not_found", "storage.error.invalid_source") from exc
        if "/".join(source_parts) != relative or source.name != path.name:
            raise self._error(op, "source_not_found", "storage.error.invalid_source")
        try:
            return path, relative, FileIdentity.from_path(path)
        except (OSError, ValueError) as exc:
            raise self._error(
                op, "unavailable", "storage.error.import_source_read_failed", retryable=True
            ) from exc

    def _reject_media_library_source(self, path: Path, *, operation: str) -> None:
        try:
            path.resolve(strict=False).relative_to(self.media_root.resolve(strict=False))
        except ValueError:
            return
        except OSError as exc:
            raise self._error(
                operation, "unavailable", "storage.error.import_source_unavailable", retryable=True
            ) from exc
        raise self._error(operation, "unsupported", "storage.error.import_source_inside_library")

    # ------------------------------------------------------------------
    # 目录浏览与导入源扫描/校验/读写
    # ------------------------------------------------------------------

    def _entry(self, path: Path, *, relative_path: str) -> BrowseEntry | None:
        try:
            st = path.stat(follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                entry_type: Literal["file", "directory"] = "directory"
                size_bytes, is_video = None, False
            elif stat.S_ISREG(st.st_mode):
                entry_type = "file"
                size_bytes, is_video = st.st_size, _is_video(path.name)
            else:
                return None
            modified_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        except (OSError, OverflowError, ValueError) as exc:
            _log_skipped_entry("browse", path, relative_path, exc)
            return None
        return BrowseEntry(
            source_ref=manual_source_ref(relative_path),
            name=path.name,
            entry_type=entry_type,
            size_bytes=size_bytes,
            modified_at=modified_at,
            is_video=is_video,
        )

    def browse(
        self, *, parent_ref: JsonObject | None, cursor: str | None, limit: int
    ) -> BrowsePage:
        if not is_strict_int(limit) or not 1 <= limit <= 200:
            raise self._error("browse", "invalid_config", "storage.error.invalid_browse_limit")
        parent_path, parent_relative = (
            (self.manual_import_root, "")
            if parent_ref is None
            else self._path_from_ref(
                parent_ref,
                root=self.manual_import_root,
                operation="browse",
                require_file=False,
                expected_kind=MANUAL_SOURCE_REF_KIND,
            )
        )
        try:
            offset = 0 if cursor in (None, "") else int(cursor)
            if offset < 0:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise self._error("browse", "invalid_config", "storage.error.invalid_browse_cursor") from exc

        try:
            children = []
            for child in parent_path.iterdir():
                relative = "/".join(filter(None, (parent_relative, child.name)))
                if (entry := self._entry(child, relative_path=relative)) is not None:
                    children.append((child.name.casefold(), child.name, entry))
        except OSError as exc:
            logger.warning(
                "local import browse directory read failed path=%s errno=%r error=%s",
                parent_path,
                getattr(exc, "errno", None),
                exc,
                exc_info=True,
            )
            raise self._error(
                "browse", "unavailable", "storage.error.directory_read_failed", retryable=True
            ) from exc

        children.sort(key=lambda item: (item[0], item[1]))
        page = children[offset : offset + limit]
        next_cursor = str(offset + limit) if offset + limit < len(children) else None
        return BrowsePage(entries=tuple(item[2] for item in page), next_cursor=next_cursor)

    def scan_import_source(
        self, *, source_ref: JsonObject, progress_callback: ScanProgressCallback | None = None
    ) -> tuple[ImportFile, ...]:
        op = "scan_import_source"
        source_root, source_kind = self._source_root_for_ref(source_ref, operation=op)
        source_path, _ = self._path_from_ref(
            source_ref, root=source_root, operation=op, expected_kind=source_kind
        )
        if not source_path.exists() or not (source_path.is_file() or source_path.is_dir()):
            raise self._error(op, "source_not_found", "storage.error.scan_root_not_found")

        last_report = last_log = float("-inf")

        def emit(message: str, current: int, total: int, *, force: bool = False) -> None:
            nonlocal last_report, last_log
            now = time.monotonic()
            if force or now - last_log >= 10:
                logger.info("本地导入扫描进度 %s", message)
                last_log = now
            if progress_callback is not None and (force or now - last_report >= 2):
                progress_callback({"current": current, "total": total, "text": message})
                last_report = now

        def report(stage_key: str, current: int, total: int, *, force: bool = False) -> None:
            key = "storage.progress.entries_processed" if total > 0 else "storage.progress.entries_checked"
            emit(
                self.translations.t(key, stage=self.translations.t(stage_key), current=current, total=total),
                current,
                total,
                force=force,
            )

        report("storage.progress.stage.enumerating", 0, 0, force=True)
        try:
            candidates: list[Path] = []
            if source_path.is_file():
                candidates.append(source_path)
                report("storage.progress.stage.enumerating", 1, 0)
            else:
                pending_dirs = [source_path]
                while pending_dirs:
                    current_dir = pending_dirs.pop()
                    try:
                        children = list(current_dir.iterdir())
                    except OSError as exc:
                        if current_dir == source_path:
                            raise
                        _log_skipped_entry(op, current_dir, posix_relative(current_dir, source_root), exc)
                        continue
                    for child in children:
                        candidates.append(child)
                        report("storage.progress.stage.enumerating", len(candidates), 0)
                        try:
                            if not child.is_symlink() and child.is_dir():
                                pending_dirs.append(child)
                        except OSError:
                            continue
        except OSError as exc:
            raise self._error(op, "unavailable", "storage.error.scan_failed", retryable=True) from exc

        total = len(candidates)
        report("storage.progress.stage.enumeration_done", total, total, force=True)
        report("storage.progress.stage.checking_files", 0, total, force=True)

        result: list[ImportFile] = []
        for index, candidate in enumerate(candidates):
            report("storage.progress.stage.checking_files", index, total)
            try:
                st = candidate.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    continue
                relative = posix_relative(candidate, source_root)
            except ValueError:
                continue
            except OSError as exc:
                try:
                    relative = posix_relative(candidate, source_root)
                except ValueError:
                    relative = None
                _log_skipped_entry(op, candidate, relative, exc)
                continue
            result.append(
                ImportFile(
                    source_ref=self._source_ref_with_relative(source_ref, relative),
                    name=candidate.name,
                    relative_path=relative,
                    size_bytes=st.st_size,
                    is_video=_is_video(candidate.name),
                )
            )
        result.sort(key=lambda item: (item.relative_path.casefold(), item.relative_path))
        emit(self.translations.t("storage.progress.scan_done", count=len(result)), total, total, force=True)
        return tuple(result)

    def validate_import_source(self, *, source_ref: JsonObject, source_disposition: str) -> None:
        del source_disposition
        op = "validate_import_source"
        source_root, source_kind = self._source_root_for_ref(source_ref, operation=op)
        source_path, _ = self._path_from_ref(
            source_ref, root=source_root, operation=op, expected_kind=source_kind
        )
        try:
            overlaps = paths_overlap(
                source_path.resolve(strict=False), self.media_root.resolve(strict=False)
            )
        except (OSError, RuntimeError) as exc:
            raise self._error(
                op, "unavailable", "storage.error.import_source_unavailable_retry", retryable=True
            ) from exc
        if overlaps:
            raise self._error(op, "invalid_config", "storage.error.import_source_overlaps_library")

    def get_import_source_identity(self, *, source: ImportFile) -> str:
        path, _, identity = self._source_for(source)
        payload = json.dumps(
            {"path": str(path), **identity.to_dict()},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return f"local-import-source-v1:{hashlib.sha256(payload).hexdigest()}"

    def read_import_file(self, *, source: ImportFile) -> ImportFileContent:
        path, relative, identity = self._source_for(source)
        try:
            content = path.read_bytes()
            if len(content) != identity.size:
                raise OSError("source changed during read")
        except OSError as exc:
            raise self._error(
                "read_import_file", "unavailable", "storage.error.import_source_read_failed", retryable=True
            ) from exc
        return ImportFileContent(
            content=content,
            deletion_receipt={
                "version": LOCAL_REF_VERSION,
                "kind": _IMPORT_FILE_RECEIPT_KIND,
                "source_ref": source.source_ref,
                "source_relative_path": relative,
                **identity.to_dict(),
            },
        )

    def delete_import_file(self, *, receipt: JsonObject) -> None:
        op = "delete_import_file"
        if (
            not isinstance(receipt, dict)
            or receipt.get("version") != LOCAL_REF_VERSION
            or receipt.get("kind") != _IMPORT_FILE_RECEIPT_KIND
        ):
            raise self._error(op, "source_not_found", "storage.error.invalid_import_source_ref")
        source, identity = self._resolve_receipt_source(
            receipt, operation=op, invalid_key="storage.error.invalid_import_source_ref"
        )
        self._reject_media_library_source(source, operation=op)
        try:
            reject_symlink_components(source)
            if not identity.matches_path(source):
                raise ValueError("source changed")
            source.unlink()
        except ValueError as exc:
            raise self._error(op, "source_not_found", "storage.error.import_source_changed") from exc
        except OSError as exc:
            raise self._error(
                op, "unavailable", "storage.error.import_source_delete_failed", retryable=True
            ) from exc

    # ------------------------------------------------------------------
    # 两阶段导入与操作日志
    # ------------------------------------------------------------------

    def _journal_path(self, operation_key: str) -> Path:
        digest = hashlib.sha256(_operation_directory(operation_key).encode("utf-8")).hexdigest()
        path = self.operation_dir / f"{digest}.json"
        reject_symlink_components(path)
        return path

    def _target_for(self, placement: ImportPlacement, operation_name: str) -> tuple[Path, str]:
        parts = _placement_parts(placement)
        target_parts = (*parts[:-1], operation_name, parts[-1])
        target_relative = "/".join(target_parts)
        target = self.media_root.joinpath(*target_parts)
        reject_symlink_components(target, include_leaf=False)
        ensure_under(target.resolve(strict=False), self.media_root.resolve(strict=False))
        return target, target_relative

    def _load_journal(self, operation_key: str, *, operation: str) -> _ImportJournal:
        try:
            raw = json.loads(self._journal_path(operation_key).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError) as exc:
            raise self._error(operation, "source_not_found", "storage.error.invalid_receipt") from exc
        except OSError as exc:
            raise self._error(
                operation, "unavailable", "storage.error.journal_unreadable", retryable=True
            ) from exc

        try:
            if (
                not isinstance(raw, dict)
                or raw.get("version") != LOCAL_REF_VERSION
                or raw.get("kind") != _OPERATION_KIND
                or raw.get("operation_key") != operation_key
                or not isinstance(raw.get("token"), str)
                or not raw["token"]
                or raw.get("state") not in _VALID_STATES
                or raw.get("source_disposition") not in {"keep", "delete_after_commit"}
            ):
                raise ValueError("invalid journal header")

            source_ref = raw.get("source_ref")
            source_root, source_kind = self._source_root_for_ref(source_ref, operation=operation)
            _, source_relative = self._path_from_ref(
                source_ref, root=source_root, operation=operation, expected_kind=source_kind
            )
            if raw.get("source_relative_path") != source_relative:
                raise ValueError("source mismatch")

            placement_rel = "/".join(relative_parts(raw.get("placement_relative_path")))
            target_path, expected_target = self._target_for(
                ImportPlacement(relative_path=placement_rel), _operation_directory(operation_key)
            )
            target_rel = "/".join(relative_parts(raw.get("target_relative_path")))
            if target_rel != expected_target:
                raise ValueError("target mismatch")

            temp_rel = "/".join(relative_parts(raw.get("temp_relative_path")))
            temp_path = self.media_root.joinpath(*temp_rel.split("/"))
            if not temp_path.name.startswith(".staging-") or temp_path.parent != target_path.parent:
                raise ValueError("temp path mismatch")
            reject_symlink_components(temp_path, include_leaf=False)

            source_id = FileIdentity.from_mapping(raw, prefix="source_")
            target_id = (
                None
                if raw["state"] == _STATE_PREPARING
                else FileIdentity.from_mapping(raw, prefix="target_")
            )
        except ProviderOperationError:
            raise
        except (ValueError, OSError, TypeError) as exc:
            raise self._error(
                operation, "source_not_found", "storage.error.invalid_operation_journal"
            ) from exc

        return _ImportJournal(
            operation_key=operation_key,
            token=raw["token"],
            state=raw["state"],
            source_ref=source_ref,
            source_relative_path=source_relative,
            placement_relative_path=placement_rel,
            target_relative_path=target_rel,
            temp_relative_path=temp_rel,
            source_disposition=raw["source_disposition"],
            source_identity=source_id,
            target_identity=target_id,
            target_path=target_path,
            temp_path=temp_path,
        )

    def _prune_old_journals(self) -> None:
        """定期清理超期终态 journal，防止 data/operations 目录无限增长。"""
        global _last_journal_prune_at
        now = time.monotonic()
        if now - _last_journal_prune_at < _JOURNAL_PRUNE_INTERVAL_SECONDS:
            return
        _last_journal_prune_at = now
        cutoff = time.time() - _JOURNAL_RETENTION_SECONDS
        try:
            for entry in self.operation_dir.iterdir():
                if not entry.name.endswith(".json") or entry.is_symlink():
                    continue
                try:
                    if entry.stat(follow_symlinks=False).st_mtime > cutoff:
                        continue
                    data = json.loads(entry.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("state") in _TERMINAL_STATES:
                        entry.unlink(missing_ok=True)
                except (OSError, ValueError):
                    continue
        except OSError:
            return

    def _write_journal(self, journal: dict[str, Any], *, operation: str) -> None:
        try:
            self.operation_dir.mkdir(parents=True, exist_ok=True)
            reject_symlink_components(self.operation_dir)
            path = self._journal_path(journal["operation_key"])
            fd, temp_name = tempfile.mkstemp(prefix=".journal-", dir=self.operation_dir)
            temporary = Path(temp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(journal, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise self._error(
                operation, "unavailable", "storage.error.journal_write_failed", retryable=True
            ) from exc
        if journal.get("state") in _TERMINAL_STATES:
            self._prune_old_journals()

    def _receipt_journal(self, receipt: object, *, operation: str) -> _ImportJournal:
        if not isinstance(receipt, dict) or set(receipt) != {"operation_key", "token"}:
            raise self._error(operation, "source_not_found", "storage.error.invalid_receipt")
        operation_key, token = receipt.get("operation_key"), receipt.get("token")
        if not isinstance(operation_key, str) or not isinstance(token, str) or not token:
            raise self._error(operation, "source_not_found", "storage.error.invalid_receipt")
        journal = self._load_journal(operation_key, operation=operation)
        if not secrets.compare_digest(token, journal.token):
            raise self._error(operation, "source_not_found", "storage.error.invalid_receipt")
        if journal.state == _STATE_PREPARING:
            raise self._error(operation, "unavailable", "storage.error.import_preparing", retryable=True)
        return journal

    def _assert_target_complete(self, journal: _ImportJournal, *, operation: str) -> None:
        expected = journal.target_identity
        if expected is None:
            raise self._error(operation, "source_not_found", "storage.error.invalid_operation_journal")
        try:
            current = FileIdentity.from_path(journal.target_path)
        except (OSError, ValueError) as exc:
            raise self._error(operation, "source_not_found", "storage.error.target_not_found") from exc
        if current.size != expected.size:
            raise self._error(operation, "source_not_found", "storage.error.target_incomplete")
        if (current.dev, current.ino, current.mtime_ns) != (
            expected.dev,
            expected.ino,
            expected.mtime_ns,
        ):
            raise self._error(operation, "source_not_found", "storage.error.target_replaced")

    def _cleanup_preparing(self, journal: _ImportJournal, *, operation: str) -> None:
        for path in (journal.temp_path, journal.target_path):
            try:
                if path.exists() or path.is_symlink():
                    reject_symlink_components(path)
                    if not path.is_file():
                        raise ValueError("staging path is not a file")
                    path.unlink()
            except OSError as exc:
                raise self._error(
                    operation, "unavailable", "storage.error.staging_cleanup_failed", retryable=True
                ) from exc
            except ValueError as exc:
                raise self._error(
                    operation, "source_not_found", "storage.error.invalid_operation_journal"
                ) from exc

    def _stage_in_place(
        self,
        *,
        source: ImportFile,
        source_path: Path,
        source_relative: str,
        source_identity: FileIdentity,
    ) -> StagedMedia:
        _, source_kind = self._source_root_for_ref(source.source_ref, operation="stage_import_file")
        if source_kind != MANUAL_SOURCE_REF_KIND:
            raise self._error("stage_import_file", "unsupported", "storage.error.in_place_manual_only")
        metadata = _probe_media_file(source_path)
        return StagedMedia(
            storage_ref=in_place_ref(source_relative, source_identity),
            receipt={
                "version": LOCAL_REF_VERSION,
                "kind": _IN_PLACE_RECEIPT_KIND,
                "source_ref": source.source_ref,
                "source_relative_path": source_relative,
                **source_identity.to_dict(),
            },
            size_bytes=source_identity.size,
            duration_seconds=max(0, int(metadata.duration_seconds or 0)),
            video_info=metadata.video_info,
            resolution=metadata.resolution,
        )

    def _write_staged_target(
        self,
        *,
        source: ImportFile,
        source_path: Path,
        source_relative: str,
        source_identity: FileIdentity,
        placement: ImportPlacement,
        target: Path,
        target_relative: str,
        operation_name: str,
        source_disposition: str,
    ) -> tuple[str, FileIdentity]:
        op = "stage_import_file"
        target_created = False
        preserve_preparing = False
        temporary: Path | None = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            reject_symlink_components(target.parent)
            temporary = target.parent / f".staging-{secrets.token_hex(12)}"
            token = secrets.token_urlsafe(32)
            preparing = _ImportJournal(
                operation_key=operation_name,
                token=token,
                state=_STATE_PREPARING,
                source_ref=source.source_ref,
                source_relative_path=source_relative,
                placement_relative_path=placement.relative_path,
                target_relative_path=target_relative,
                temp_relative_path=posix_relative(temporary, self.media_root),
                source_disposition=source_disposition,
                source_identity=source_identity,
                target_identity=None,
                target_path=target,
                temp_path=temporary,
            )
            self._write_journal(preparing.to_dict(), operation=op)

            try:
                os.link(source_path, temporary)
            except OSError:
                shutil.copy2(source_path, temporary)

            if temporary.stat().st_size != source_identity.size:
                raise OSError("source changed during staging")
            os.replace(temporary, target)
            temporary = None
            target_created = True

            target_identity = FileIdentity.from_path(target)
            staged = replace(preparing, state=_STATE_STAGED, target_identity=target_identity)
            # target 已落位：若此次写 journal 失败，保留 preparing 记录由下次重试清理 target。
            preserve_preparing = True
            self._write_journal(staged.to_dict(), operation=op)
            return token, target_identity
        except ProviderOperationError:
            if target_created and not preserve_preparing:
                target.unlink(missing_ok=True)
            raise
        except (OSError, ValueError) as exc:
            if target_created and not preserve_preparing:
                target.unlink(missing_ok=True)
            raise self._error(op, "unavailable", "storage.error.media_write_failed", retryable=True) from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def stage_import_file(
        self,
        *,
        source: ImportFile,
        placement: ImportPlacement,
        source_disposition: Literal["keep", "delete_after_commit", "in_place"],
        operation_key: str,
    ) -> StagedMedia:
        op = "stage_import_file"
        if source_disposition not in {"keep", "delete_after_commit", "in_place"}:
            raise self._error(op, "invalid_config", "storage.error.invalid_disposition")
        try:
            operation_name = _operation_directory(operation_key)
        except ValueError as exc:
            raise self._error(op, "invalid_config", "storage.error.invalid_operation_key") from exc

        source_path, source_relative, source_identity = self._source_for(source)
        if source_disposition == "in_place":
            return self._stage_in_place(
                source=source,
                source_path=source_path,
                source_relative=source_relative,
                source_identity=source_identity,
            )
        if source_disposition == "delete_after_commit":
            self._reject_media_library_source(source_path, operation=op)

        try:
            target, target_relative = self._target_for(placement, operation_name)
        except (OSError, TypeError, ValueError) as exc:
            raise self._error(op, "invalid_config", "storage.error.invalid_target_path") from exc

        try:
            journal_path = self._journal_path(operation_name)
            existing = self._load_journal(operation_name, operation=op) if journal_path.exists() else None
        except (OSError, ValueError) as exc:
            raise self._error(op, "unavailable", "storage.error.media_write_failed", retryable=True) from exc

        if existing is not None:
            if not existing.matches_request(
                source_relative=source_relative,
                source_ref=source.source_ref,
                placement_relative=placement.relative_path,
                target_relative=target_relative,
                source_disposition=source_disposition,
            ):
                raise self._error(op, "invalid_config", "storage.error.operation_key_conflict")
            if existing.state == _STATE_PREPARING:
                self._cleanup_preparing(existing, operation=op)
                journal_path.unlink(missing_ok=True)
            elif existing.state == _STATE_ABORTED:
                raise self._error(op, "invalid_config", "storage.error.operation_aborted")
            else:
                self._assert_target_complete(existing, operation=op)
                metadata = _probe_media_file(source_path)
                assert existing.target_identity is not None
                return StagedMedia(
                    storage_ref=media_ref(target_relative),
                    receipt={"operation_key": operation_name, "token": existing.token},
                    size_bytes=existing.target_identity.size,
                    duration_seconds=max(0, int(metadata.duration_seconds or 0)),
                    video_info=metadata.video_info,
                    resolution=metadata.resolution,
                )

        if target.exists() or target.is_symlink():
            raise self._error(op, "invalid_config", "storage.error.target_exists")

        metadata = _probe_media_file(source_path)
        token, target_identity = self._write_staged_target(
            source=source,
            source_path=source_path,
            source_relative=source_relative,
            source_identity=source_identity,
            placement=placement,
            target=target,
            target_relative=target_relative,
            operation_name=operation_name,
            source_disposition=source_disposition,
        )
        return StagedMedia(
            storage_ref=media_ref(target_relative),
            receipt={"operation_key": operation_name, "token": token},
            size_bytes=target_identity.size,
            duration_seconds=max(0, int(metadata.duration_seconds or 0)),
            video_info=metadata.video_info,
            resolution=metadata.resolution,
        )

    def finalize_import(self, *, receipt: JsonObject) -> None:
        op = "finalize_import"
        if isinstance(receipt, dict) and receipt.get("kind") == _IN_PLACE_RECEIPT_KIND:
            path, identity = self._resolve_receipt_source(
                receipt,
                operation=op,
                invalid_key="storage.error.invalid_in_place_receipt",
                manual_only=True,
            )
            if not identity.matches_path(path):
                raise self._error(op, "source_not_found", "storage.error.source_changed_in_place")
            return

        journal = self._receipt_journal(receipt, operation=op)
        if journal.state in _TERMINAL_STATES:
            return
        self._assert_target_complete(journal, operation=op)

        if journal.source_disposition == "delete_after_commit":
            source_root, source_kind = self._source_root_for_ref(journal.source_ref, operation=op)
            source, _ = self._path_from_ref(
                journal.source_ref, root=source_root, operation=op, expected_kind=source_kind
            )
            self._reject_media_library_source(source, operation=op)
            try:
                if source.exists() or source.is_symlink():
                    reject_symlink_components(source)
                    if not journal.source_identity.matches_path(source):
                        raise ValueError("source changed")
                    source.unlink()
            except ValueError as exc:
                raise self._error(op, "source_not_found", "storage.error.import_source_changed") from exc
            except OSError as exc:
                raise self._error(
                    op, "unavailable", "storage.error.import_source_delete_failed", retryable=True
                ) from exc

        updated = journal.to_dict()
        updated["state"] = _STATE_FINALIZED
        self._write_journal(updated, operation=op)

    def abort_import(self, *, receipt: JsonObject) -> None:
        op = "abort_import"
        if isinstance(receipt, dict) and receipt.get("kind") == _IN_PLACE_RECEIPT_KIND:
            return
        journal = self._receipt_journal(receipt, operation=op)
        if journal.state in _TERMINAL_STATES:
            return
        try:
            if journal.target_path.exists() or journal.target_path.is_symlink():
                self._assert_target_complete(journal, operation=op)
                journal.target_path.unlink()
        except OSError as exc:
            raise self._error(op, "unavailable", "storage.error.staging_delete_failed", retryable=True) from exc
        updated = journal.to_dict()
        updated["state"] = _STATE_ABORTED
        self._write_journal(updated, operation=op)

    def delete_media(self, *, media: MediaHandle) -> None:
        if is_external_media_ref(media.storage_ref):
            raise self._error("delete_media", "unsupported", "storage.error.media_undeletable")
        if is_in_place_ref(media.storage_ref):
            return
        path, _ = self._path_from_ref(
            media.storage_ref, root=self.media_root, operation="delete_media", expected_kind=MEDIA_REF_KIND
        )
        try:
            if path.exists() or path.is_symlink():
                reject_symlink_components(path)
                if not path.is_file():
                    raise ValueError("media is not file")
                path.unlink()
        except ValueError as exc:
            raise self._error("delete_media", "source_not_found", "storage.error.media_undeletable") from exc
        except OSError as exc:
            raise self._error(
                "delete_media", "unavailable", "storage.error.media_delete_failed", retryable=True
            ) from exc

    # ------------------------------------------------------------------
    # 跨媒体库迁移、元数据探测、播放、缩略图与剪辑
    # ------------------------------------------------------------------

    @contextmanager
    def open_transfer_source(self, *, media: MediaHandle) -> Iterator[_LocalTransferSource]:
        path = self._media_path(media, operation="open_transfer_source")
        with open_local_transfer_source(
            owner=self,
            media=media,
            path=path,
            translations=self.translations,
            error_factory=self._error,
            hash_reader=_read_transfer_content_hashes,
        ) as source:
            yield source

    def cleanup_transfer_source(self, *, media: MediaHandle, source: MediaTransferSource) -> None:
        op = "cleanup_transfer_source"
        if (
            not isinstance(source, _LocalTransferSource)
            or source._owner is not self
            or source._media != media
        ):
            raise self._error(op, "invalid_config", "storage.error.transfer_source_mismatch")
        if is_in_place_ref(media.storage_ref) or is_external_media_ref(media.storage_ref):
            return
        try:
            source._ensure_open()
            path = self._media_path(media, operation=op)
            if path != source._path:
                raise ValueError("source path changed")
            source.assert_unchanged()
            path.unlink()
        except (ValueError, OSError):
            raise self._error(op, "unavailable", "storage.error.source_cleanup_incomplete") from None
        except ProviderOperationError:
            raise self._error(op, "unavailable", "storage.error.source_identity_unconfirmed") from None

    def probe_duration_seconds(self, *, media: MediaHandle) -> int:
        path = self._media_path(media, operation="probe_duration_seconds")
        return max(0, int(_probe_media_file(path).duration_seconds or 0))

    def probe_video_info(self, *, media: MediaHandle) -> JsonObject | None:
        return _probe_media_file(
            self._media_path(media, operation="probe_video_info")
        ).video_info

    def probe_resolution(self, *, media: MediaHandle) -> str | None:
        resolution = _probe_media_file(
            self._media_path(media, operation="probe_resolution")
        ).resolution
        return resolution if isinstance(resolution, str) else None

    def open_cover_source(self, *, media: MediaHandle) -> BinaryIO:
        path = self._media_path(media, operation="open_cover_source")
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            return os.fdopen(os.open(path, flags), "rb")
        except OSError as exc:
            raise self._error(
                "open_cover_source", "unavailable", "storage.error.media_read_error", retryable=True
            ) from exc

    def compute_file_hash(self, *, media: MediaHandle) -> str:
        op = "compute_file_hash"
        size = media.file_size_bytes
        if not is_strict_int(size) or size < 0:
            raise self._error(op, "invalid_config", "storage.error.invalid_media_size")
        path = self._media_path(media, operation=op)
        try:
            return compute_sampled_file_hash(path, size)
        except FileNotFoundError as exc:
            raise self._error(op, "source_not_found", "storage.error.media_not_found") from exc
        except (OSError, ValueError) as exc:
            raise self._error(op, "unavailable", "storage.error.media_read_failed", retryable=True) from exc

    def _resolve_playback_file(self, media: MediaHandle) -> tuple[Path, int]:
        path, st = self._resolve_playback_stat(media)
        return path, st.st_size

    def _resolve_playback_stat(self, media: MediaHandle) -> tuple[Path, os.stat_result]:
        path = self._media_path(media, operation="playback")
        try:
            return path, path.stat(follow_symlinks=False)
        except OSError as exc:
            raise self._error(
                "playback", "unavailable", "storage.error.media_read_error", retryable=True
            ) from exc

    async def open_playback_source(
        self, *, media: MediaHandle, context: PlaybackContext
    ) -> LocalFilePlaybackSource:
        if context.resource_path not in {"", None}:
            raise self._error("playback", "unsupported", "storage.error.unsupported_subresource")
        path, st = await asyncio.to_thread(self._resolve_playback_stat, media)
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return LocalFilePlaybackSource(
            identity=(
                "local",
                media.media_id,
                str(path),
                st.st_dev,
                st.st_ino,
                st.st_size,
                st.st_mtime_ns,
            ),
            file_path=path,
            file_size=st.st_size,
            content_type=media_type,
            policy=_LOCAL_PLAYBACK_LANE_POLICY,
        )

    async def handle_playback(self, *, media: MediaHandle, context: PlaybackContext) -> Response:
        if context.resource_path not in {"", None}:
            raise self._error("playback", "unsupported", "storage.error.unsupported_subresource")
        path, size = await asyncio.to_thread(self._resolve_playback_file, media)
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        range_header = context.request.headers.get("range")
        status_code, start, length = 200, 0, size
        headers = {"Accept-Ranges": "bytes", "Content-Length": str(size)}
        if range_header:
            requested = parse_byte_range(range_header, size)
            if requested is None:
                return Response(
                    status_code=416,
                    media_type=media_type,
                    headers={"Accept-Ranges": "bytes", "Content-Range": f"bytes */{size}"},
                )
            start, end = requested
            status_code, length = 206, end - start + 1
            headers["Content-Length"] = str(length)
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        if context.request.method.upper() == "HEAD":
            return Response(status_code=status_code, media_type=media_type, headers=headers)

        def stream() -> Iterator[bytes]:
            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(path, flags), "rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(_PLAYBACK_CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(stream(), status_code=status_code, media_type=media_type, headers=headers)

    def _build_merged_layout(self, *, medias: tuple[MediaHandle, ...]):
        try:
            entries = [
                (media.media_id, self._media_path(media, operation="merged_playback"))
                for media in medias
            ]
            return build_layout(entries)
        except Mp4MergeError as exc:
            if exc.i18n_key:
                raise self._error("merged_playback", "unsupported", exc.i18n_key) from exc
            raise ProviderOperationError(
                provider_key="local",
                operation="merged_playback",
                code="unsupported",
                safe_message=exc.message,
                retryable=False,
            ) from exc
        except OSError as exc:
            raise self._error(
                "merged_playback", "unavailable", "storage.error.media_read_failed", retryable=True
            ) from exc

    def preflight_merged_playback(self, *, medias: tuple[MediaHandle, ...]) -> None:
        self._build_merged_layout(medias=medias)

    async def handle_merged_playback(
        self, *, medias: tuple[MediaHandle, ...], context: PlaybackContext
    ) -> Response:
        if context.resource_path != "stream.mp4":
            raise self._error(
                "merged_playback", "source_not_found", "storage.error.merged_resource_not_found"
            )
        layout = await asyncio.to_thread(self._build_merged_layout, medias=medias)
        return merged_range_requests_response(context.request, layout, "video/mp4")

    def _workspace_path(self, workspace: Path, *, operation: str) -> Path:
        try:
            resolved = normalize_root_path(str(workspace))
            resolved.mkdir(parents=True, exist_ok=True)
            reject_symlink_components(resolved)
            return resolved
        except (OSError, ValueError) as exc:
            raise self._error(
                operation, "unavailable", "storage.error.workspace_unavailable", retryable=True
            ) from exc

    def generate_thumbnails(
        self,
        *,
        media: MediaHandle,
        workspace: Path,
        progress_callback: Callable[[str], None] | None = None,
    ) -> ThumbnailGeneration:
        if progress_callback:
            progress_callback(self.translations.t("storage.progress.opening_video"))
        return generate_video_thumbnails(
            source=self._media_path(media, operation="generate_thumbnails"),
            workspace=self._workspace_path(workspace, operation="generate_thumbnails"),
            media_id=media.media_id,
            duration_hint=int(media.duration_seconds or 0),
            translations=self.translations,
            error_factory=self._error,
            progress_callback=progress_callback,
        )

    def create_clip(
        self,
        *,
        media: MediaHandle,
        start_offset_seconds: int,
        end_offset_seconds: int,
        workspace: Path,
    ) -> ClipArtifact:
        if (
            not is_strict_int(start_offset_seconds)
            or not is_strict_int(end_offset_seconds)
            or start_offset_seconds < 0
            or end_offset_seconds <= start_offset_seconds
        ):
            raise self._error("create_clip", "invalid_config", "storage.error.invalid_clip_range")
        return remux_video_clip(
            source=self._media_path(media, operation="create_clip"),
            workspace=self._workspace_path(workspace, operation="create_clip"),
            media_id=media.media_id,
            start_offset_seconds=start_offset_seconds,
            end_offset_seconds=end_offset_seconds,
            error_factory=self._error,
        )


__all__ = [
    "DOWNLOAD_SOURCE_REF_KIND",
    "IN_PLACE_MEDIA_REF_KIND",
    "LOCAL_REF_VERSION",
    "MANUAL_SOURCE_REF_KIND",
    "MEDIA_REF_KIND",
    "LocalStorageProvider",
    "_LocalTransferReader",
    "_gcid_block_size",
    "_read_transfer_content_hashes",
]
