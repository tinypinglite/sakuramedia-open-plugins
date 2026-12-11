"""本地存储插件共享的路径安全、文件身份、Range 解析与错误构造工具。"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from src.plugins.provider_protocol import JsonObject, ProviderOperationError

from .translations import Translator

LOCAL_REF_VERSION = 1
MEDIA_REF_KIND = "media_local_path"
MANUAL_SOURCE_REF_KIND = "manual_local_path"
DOWNLOAD_SOURCE_REF_KIND = "download_local_path"
IN_PLACE_MEDIA_REF_KIND = "in_place_local_path"
EXTERNAL_MEDIA_REF_KIND = "external_local_path"
EXTERNAL_SCAN_ROOT_REF_KIND = "local_scan_root"
EXTERNAL_SIDECAR_REF_KIND = "external_local_entry"

IDENTITY_FIELDS = ("source_dev", "source_ino", "source_size", "source_mtime_ns")

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

ProviderErrorCode = Literal[
    "invalid_config",
    "authentication_failed",
    "source_not_found",
    "task_not_managed",
    "source_blacklisted",
    "unsupported",
    "unavailable",
]


def is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class TranslatedErrors:
    """将插件语言包 key 组装为安全的 ``ProviderOperationError``。"""

    translations: Translator

    def _error(
        self,
        operation: str,
        code: ProviderErrorCode,
        key: str,
        *,
        retryable: bool = False,
    ) -> ProviderOperationError:
        return ProviderOperationError(
            provider_key="local",
            operation=operation,
            code=code,
            safe_message=self.translations.t(key),
            retryable=retryable,
        )


@dataclass(frozen=True)
class FileIdentity:
    """用设备号、inode、字节数和纳秒修改时间标识一个未变化的常规文件。"""

    dev: int
    ino: int
    size: int
    mtime_ns: int

    @classmethod
    def from_stat(cls, st: os.stat_result) -> FileIdentity:
        return cls(
            dev=int(st.st_dev),
            ino=int(st.st_ino),
            size=int(st.st_size),
            mtime_ns=int(st.st_mtime_ns),
        )

    @classmethod
    def from_path(cls, path: Path) -> FileIdentity:
        st = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not a regular file")
        return cls.from_stat(st)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *, prefix: str = "source_") -> FileIdentity:
        fields = (f"{prefix}dev", f"{prefix}ino", f"{prefix}size", f"{prefix}mtime_ns")
        values = [data.get(name) for name in fields]
        if not all(is_strict_int(value) for value in values):
            raise ValueError("invalid file identity")
        dev, ino, size, mtime_ns = values
        return cls(dev=dev, ino=ino, size=size, mtime_ns=mtime_ns)

    def to_dict(self, *, prefix: str = "source_") -> dict[str, int]:
        return {
            f"{prefix}dev": self.dev,
            f"{prefix}ino": self.ino,
            f"{prefix}size": self.size,
            f"{prefix}mtime_ns": self.mtime_ns,
        }

    def matches_path(self, path: Path) -> bool:
        try:
            return FileIdentity.from_path(path) == self
        except (OSError, ValueError):
            return False


def relative_parts(value: object, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, str) or "\x00" in value or "\\" in value:
        raise ValueError("unsafe relative path")
    if not value and allow_empty:
        return ()
    if not value or value.startswith("/"):
        raise ValueError("unsafe relative path")
    parts = tuple(value.split("/"))
    if any(not part or part in {".", ".."} for part in parts):
        raise ValueError("unsafe relative path")
    return parts


def reject_symlink_components(path: Path, *, include_leaf: bool = True) -> None:
    """不跟随符号链接，逐级拒绝路径中的任意符号链接组件。"""
    current = Path(path.anchor) if path.anchor else Path()
    for index, part in enumerate(path.parts):
        if index == 0 and path.anchor and part == path.anchor:
            continue
        current = current / part
        if current.is_symlink() and (include_leaf or current != path):
            raise ValueError("symlink path")


def normalize_root_path(value: object) -> Path:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError("invalid root")
    raw = Path(value).expanduser()
    # 相对路径在配置/构造时一次性转为绝对路径，避免受后续工作目录变更影响。
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    reject_symlink_components(raw)
    return raw.resolve(strict=False)


def ensure_under(path: Path, root: Path) -> None:
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError("path escapes root") from exc


def paths_overlap(left: Path, right: Path) -> bool:
    try:
        left.relative_to(right)
        return True
    except ValueError:
        pass
    try:
        right.relative_to(left)
        return True
    except ValueError:
        return False


def posix_relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def parse_byte_range(range_header: str, total_size: int) -> tuple[int, int] | None:
    """按 RFC 9110 解析单个字节区间，超出文件尾部的 end 自动截断；无效时返回 None。"""
    match = _RANGE_RE.fullmatch(range_header.strip())
    if match is None or total_size <= 0:
        return None
    start_text, end_text = match.groups()
    if not start_text and not end_text:
        return None
    if not start_text:
        suffix = int(end_text)
        if suffix <= 0:
            return None
        return max(0, total_size - suffix), total_size - 1
    start = int(start_text)
    if start >= total_size:
        return None
    end = int(end_text) if end_text else total_size - 1
    if end < start:
        return None
    return start, min(end, total_size - 1)


def media_ref(relative_path: str) -> JsonObject:
    return {
        "version": LOCAL_REF_VERSION,
        "kind": MEDIA_REF_KIND,
        "relative_path": relative_path,
    }


def manual_source_ref(relative_path: str) -> JsonObject:
    return {
        "version": LOCAL_REF_VERSION,
        "kind": MANUAL_SOURCE_REF_KIND,
        "relative_path": relative_path,
    }


def in_place_ref(relative_path: str, identity: FileIdentity) -> JsonObject:
    return {
        "version": LOCAL_REF_VERSION,
        "kind": IN_PLACE_MEDIA_REF_KIND,
        "relative_path": relative_path,
        **identity.to_dict(),
    }


def is_in_place_ref(ref: object) -> bool:
    return isinstance(ref, dict) and ref.get("kind") == IN_PLACE_MEDIA_REF_KIND


def external_media_ref(
    root_path: str, relative_path: str, identity: FileIdentity
) -> JsonObject:
    return {
        "version": LOCAL_REF_VERSION,
        "kind": EXTERNAL_MEDIA_REF_KIND,
        "root_path": root_path,
        "relative_path": relative_path,
        "read_only": True,
        **identity.to_dict(),
    }


def is_external_media_ref(ref: object) -> bool:
    return isinstance(ref, dict) and ref.get("kind") == EXTERNAL_MEDIA_REF_KIND


def external_scan_root_ref(path: str) -> JsonObject:
    return {
        "version": LOCAL_REF_VERSION,
        "kind": EXTERNAL_SCAN_ROOT_REF_KIND,
        "path": path,
    }


def external_entry_ref(root_path: str, relative_path: str) -> JsonObject:
    return {
        "version": LOCAL_REF_VERSION,
        "kind": EXTERNAL_SIDECAR_REF_KIND,
        "root_path": root_path,
        "relative_path": relative_path,
    }
