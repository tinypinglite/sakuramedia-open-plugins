"""跨媒体库迁移使用的本地只读传输会话与内容哈希计算。"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from src.plugins.provider_protocol import (
    MediaHandle,
    MediaTransferSourceInfo,
    ProviderOperationError,
)

from .common import FileIdentity, TranslatedErrors, is_strict_int
from .translations import Translator

_GCID_MIN_BLOCK_BYTES = 0x40000
_GCID_MAX_BLOCK_BYTES = 0x200000
_GCID_MAX_BLOCKS = 0x200


def is_lower_hex(value: object, length: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) == length
        and all(ch in "0123456789abcdef" for ch in value)
    )


def is_hex(value: object, length: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) == length
        and all(ch in "0123456789abcdefABCDEF" for ch in value)
    )


def _gcid_block_size(size_bytes: int) -> int:
    block_size = _GCID_MIN_BLOCK_BYTES
    while size_bytes > block_size * _GCID_MAX_BLOCKS and block_size < _GCID_MAX_BLOCK_BYTES:
        block_size <<= 1
    return block_size


class _LocalTransferReader(TranslatedErrors):
    """基于单一稳定 fd 的独立逻辑游标（使用 pread，不共享偏移也不暴露路径）。"""

    def __init__(self, source: _LocalTransferSource) -> None:
        self._source = source
        self.translations = source.translations
        self._position = 0
        self._closed = False

    def _close(self) -> None:
        self._closed = True

    def read(self, size: int = -1) -> bytes:
        self._ensure_open()
        if not is_strict_int(size):
            raise TypeError("read size must be an integer")
        remaining = max(0, self._source.info.size_bytes - self._position)
        to_read = remaining if size < 0 else min(size, remaining)
        if to_read == 0:
            return b""
        try:
            data = os.pread(self._source._fd, to_read, self._position)
        except OSError as exc:
            raise self._error(
                "open_transfer_source", "unavailable", "storage.error.media_read_failed", retryable=True
            ) from exc
        self._position += len(data)
        return data

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        self._ensure_open()
        if not is_strict_int(offset):
            raise TypeError("seek offset must be an integer")
        if whence == os.SEEK_SET:
            position = offset
        elif whence == os.SEEK_CUR:
            position = self._position + offset
        elif whence == os.SEEK_END:
            position = self._source.info.size_bytes + offset
        else:
            raise ValueError("invalid seek whence")
        if position < 0:
            raise ValueError("negative seek position")
        self._position = position
        return position

    def _ensure_open(self) -> None:
        if self._closed:
            raise ValueError("I/O operation on closed transfer reader")
        self._source._ensure_open()


class _LocalTransferSource(TranslatedErrors):
    """持有稳定 fd 与初始 stat 快照的传输源，在迁移前后校验文件未被替换或修改。"""

    def __init__(
        self,
        *,
        owner: object,
        media: MediaHandle,
        path: Path,
        fd: int,
        snapshot: FileIdentity,
        translations: Translator,
    ) -> None:
        self._owner = owner
        self._media = media
        self._path = path
        self._fd = fd
        self._snapshot = snapshot
        self.translations = translations
        self.info = MediaTransferSourceInfo(file_name=path.name, size_bytes=snapshot.size)
        self._closed = False

    @contextmanager
    def open_reader(self) -> Iterator[_LocalTransferReader]:
        self._ensure_open()
        reader = _LocalTransferReader(self)
        try:
            yield reader
        finally:
            reader._close()

    def assert_unchanged(self) -> None:
        self._ensure_open()
        try:
            fd_stat = os.fstat(self._fd)
        except OSError as exc:
            raise self._error(
                "open_transfer_source", "unavailable", "storage.error.media_read_failed", retryable=True
            ) from exc
        if not stat.S_ISREG(fd_stat.st_mode) or FileIdentity.from_stat(fd_stat) != self._snapshot:
            raise self._error("open_transfer_source", "source_not_found", "storage.error.media_changed")
        try:
            path_stat = os.stat(self._path, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise self._error(
                "open_transfer_source", "source_not_found", "storage.error.media_changed"
            ) from exc
        except OSError as exc:
            raise self._error(
                "open_transfer_source", "unavailable", "storage.error.media_read_failed", retryable=True
            ) from exc
        if (
            not stat.S_ISREG(path_stat.st_mode)
            or FileIdentity.from_stat(path_stat) != self._snapshot
        ):
            raise self._error("open_transfer_source", "source_not_found", "storage.error.media_changed")

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            os.close(self._fd)
        except OSError:
            pass

    def _ensure_open(self) -> None:
        if self._closed:
            raise ValueError("I/O operation on closed transfer source")


def _read_transfer_content_hashes(source: _LocalTransferSource) -> tuple[str, str, str]:
    md5 = hashlib.md5(usedforsecurity=False)
    sha1 = hashlib.sha1()
    gcid = hashlib.sha1()
    remaining = source.info.size_bytes
    block_size = _gcid_block_size(remaining)
    with source.open_reader() as reader:
        while remaining:
            wanted = min(block_size, remaining)
            block = bytearray()
            while len(block) < wanted:
                chunk = reader.read(wanted - len(block))
                if not chunk:
                    raise ValueError("transfer source ended during hashing")
                block.extend(chunk)
            md5.update(block)
            sha1.update(block)
            gcid.update(hashlib.sha1(block).digest())
            remaining -= len(block)
    return md5.hexdigest(), sha1.hexdigest(), gcid.hexdigest().upper()


@contextmanager
def open_local_transfer_source(
    *,
    owner: object,
    media: MediaHandle,
    path: Path,
    translations: Translator,
    error_factory: Callable[..., ProviderOperationError],
    hash_reader: Callable[[_LocalTransferSource], tuple[str, str, str]] = _read_transfer_content_hashes,
) -> Iterator[_LocalTransferSource]:
    """打开稳定 fd 并在未命中缓存时计算 MD5/SHA1/GCID，退出时确保释放 fd。"""
    operation = "open_transfer_source"
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise error_factory(operation, "source_not_found", "storage.error.media_not_found") from exc
    except OSError as exc:
        raise error_factory(
            operation, "unavailable", "storage.error.media_read_failed", retryable=True
        ) from exc

    try:
        fd_stat = os.fstat(fd)
        if not stat.S_ISREG(fd_stat.st_mode):
            raise ValueError("media is not a regular file")
        snapshot = FileIdentity.from_stat(fd_stat)
        if snapshot.size != media.file_size_bytes:
            raise ValueError("media size changed")
        has_cached = is_lower_hex(media.content_md5, 32) and is_lower_hex(media.content_sha1, 40)
        cached_gcid = media.content_gcid if is_hex(media.content_gcid, 40) else None
        source = _LocalTransferSource(
            owner=owner,
            media=media,
            path=path,
            fd=fd,
            snapshot=snapshot,
            translations=translations,
        )
        source.info = MediaTransferSourceInfo(
            file_name=path.name,
            size_bytes=snapshot.size,
            content_md5=media.content_md5 if has_cached else None,
            content_sha1=media.content_sha1 if has_cached else None,
            content_gcid=cached_gcid if has_cached else None,
        )
    except ValueError as exc:
        os.close(fd)
        raise error_factory(operation, "source_not_found", "storage.error.media_unreadable") from exc
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        raise error_factory(
            operation, "unavailable", "storage.error.media_read_failed", retryable=True
        ) from exc

    try:
        if not has_cached:
            try:
                content_md5, content_sha1, content_gcid = hash_reader(source)
            except ProviderOperationError:
                raise
            except (OSError, ValueError) as exc:
                raise error_factory(
                    operation, "unavailable", "storage.error.media_read_failed", retryable=True
                ) from exc
            source.info = MediaTransferSourceInfo(
                file_name=path.name,
                size_bytes=snapshot.size,
                content_md5=content_md5,
                content_sha1=content_sha1,
                content_gcid=content_gcid,
            )
        source.assert_unchanged()
        yield source
    finally:
        source._close()
