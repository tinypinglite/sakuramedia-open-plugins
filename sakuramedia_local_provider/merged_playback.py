"""本地虚拟合并 MP4 的布局缓存（LRU+TTL）与 Range 流式响应。"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from pathlib import Path

from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from .common import parse_byte_range
from .merged_mp4 import (
    MergedLayout,
    Mp4MergeError,
    build_merged_layout,
    parse_file,
)

_CACHE_TTL_SECONDS = 300
_CACHE_MAX_ENTRIES = 64
_STREAM_CHUNK_SIZE = 65_536

_CacheKey = tuple[tuple[int, str, int, int], ...]
_cache: OrderedDict[_CacheKey, tuple[float, MergedLayout]] = OrderedDict()
_cache_lock = threading.Lock()


def _cache_key(entries: list[tuple[int, Path]]) -> _CacheKey:
    keys: list[tuple[int, str, int, int]] = []
    for media_id, path in entries:
        st = path.stat(follow_symlinks=False)
        keys.append((media_id, str(path), st.st_size, st.st_mtime_ns))
    return tuple(keys)


def _evict_expired(now: float) -> None:
    stale_keys = [
        key for key, (built_at, _layout) in _cache.items() if now - built_at > _CACHE_TTL_SECONDS
    ]
    for key in stale_keys:
        _cache.pop(key, None)


def build_layout(entries: list[tuple[int, Path]]) -> MergedLayout:
    if len(entries) < 2:
        raise Mp4MergeError(
            "合并播放至少需要 2 个分段",
            error_code="merged_mp4_need_at_least_two",
            i18n_key="storage.error.merged_mp4.need_at_least_two",
        )
    cache_key = _cache_key(entries)
    now = time.monotonic()

    with _cache_lock:
        _evict_expired(now)
        cached = _cache.get(cache_key)
        if cached is not None:
            _cache.move_to_end(cache_key)
            return cached[1]

    # 磁盘读取与 moov 解析在锁外执行，避免慢盘请求阻塞其他影片的合并播放。
    layout = build_merged_layout([parse_file(str(path)) for _media_id, path in entries])

    with _cache_lock:
        now = time.monotonic()
        _evict_expired(now)
        _cache[cache_key] = (now, layout)
        _cache.move_to_end(cache_key)
        while len(_cache) > _CACHE_MAX_ENTRIES:
            _cache.popitem(last=False)
    return layout


def _stream_merged_range(
    layout: MergedLayout,
    start: int,
    end: int,
    chunk_size: int = _STREAM_CHUNK_SIZE,
) -> Iterator[bytes]:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    for kind, arg, offset, length in layout.resolve_range(start, end + 1):
        if kind == "mem":
            data = arg
            assert isinstance(data, bytes)
            for pos in range(0, len(data), chunk_size):
                yield data[pos : pos + chunk_size]
            continue

        path = arg
        assert isinstance(path, str)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            stream.seek(offset)
            remaining = length
            while remaining > 0:
                chunk = stream.read(min(chunk_size, remaining))
                if not chunk:
                    break
                yield chunk
                remaining -= len(chunk)


def merged_range_requests_response(
    request: Request,
    layout: MergedLayout,
    content_type: str,
) -> Response:
    total_size = layout.total_size
    range_header = request.headers.get("range")

    headers = {
        "content-type": content_type,
        "accept-ranges": "bytes",
        "content-encoding": "identity",
        "content-length": str(total_size),
        "access-control-expose-headers": (
            "content-type, accept-ranges, content-length, "
            "content-range, content-encoding"
        ),
    }
    start = 0
    end = total_size - 1
    status_code = 200

    if range_header is not None:
        parsed = parse_byte_range(range_header, total_size)
        if parsed is None:
            return Response(
                status_code=416,
                media_type=content_type,
                headers={
                    "accept-ranges": "bytes",
                    "content-range": f"bytes */{total_size}",
                },
            )
        start, end = parsed
        headers["content-length"] = str(end - start + 1)
        headers["content-range"] = f"bytes {start}-{end}/{total_size}"
        status_code = 206

    if request.method.upper() == "HEAD":
        return Response(status_code=status_code, media_type=content_type, headers=headers)

    return StreamingResponse(
        _stream_merged_range(layout, start, end),
        headers=headers,
        status_code=status_code,
    )
