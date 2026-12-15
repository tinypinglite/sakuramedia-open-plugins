"""A sequential, seekable Range reader for 115 direct URLs."""

from __future__ import annotations

import random
import re
import time

import httpx
from typing_extensions import Self

from .exceptions import Cloud115RequestError

_CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")
_RETRY_BACKOFFS = (0.5, 1.0)


class Cloud115RangeReader:
    """File-like source for PyAV; strictly one upstream Range request is in flight."""

    def __init__(
        self,
        url: str,
        *,
        user_agent: str,
        file_size_bytes: int,
        chunk_size: int = 4 * 1024 * 1024,
        max_sequential_chunk_size: int = 1024 * 1024,
        max_fetched_bytes: int | None = None,
        request_delay_range: tuple[float, float] | None = None,
    ) -> None:
        if not url or not user_agent or file_size_bytes <= 0 or chunk_size <= 0:
            raise ValueError("invalid 115 range reader arguments")
        self._url = url
        self._user_agent = user_agent
        self._file_size = file_size_bytes
        self._chunk_size = chunk_size
        self._max_sequential_chunk_size = max(self._chunk_size, max_sequential_chunk_size)
        self._max_fetched_bytes = max_fetched_bytes
        self._request_delay_range = request_delay_range
        self._client = httpx.Client(
            timeout=30.0,
            trust_env=False,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        )
        self._position = 0
        self._buffer = b""
        self._buffer_start = 0
        self._last_fetch_end = -1
        self._sequential_streak = 0
        self.fetched_bytes = 0

    @property
    def file_size(self) -> int:
        return self._file_size

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self._position = offset
        elif whence == 1:
            self._position += offset
        elif whence == 2:
            self._position = self._file_size + offset
        else:
            raise ValueError("unsupported seek origin")
        self._position = max(0, self._position)
        return self._position

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = self._file_size - self._position
        output = bytearray()
        while size > 0 and self._position < self._file_size:
            offset = self._position - self._buffer_start
            if 0 <= offset < len(self._buffer):
                take = min(size, len(self._buffer) - offset)
                output += self._buffer[offset : offset + take]
                self._position += take
                size -= take
                continue
            self._fetch(self._position, size)
        return bytes(output)

    def read_range(self, start: int, length: int) -> bytes:
        """按精确字节区间单次拉取（不按 chunk_size 放大，也不污染顺序读缓冲）。"""
        if start < 0 or length < 0:
            raise ValueError("invalid 115 range reader slice")
        if length == 0 or start >= self._file_size:
            return b""
        count = min(length, self._file_size - start)
        return self._request_range(start, count)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _request_range(self, start: int, count: int) -> bytes:
        remaining: int | None = None
        if self._max_fetched_bytes is not None:
            remaining = self._max_fetched_bytes - self.fetched_bytes
            if remaining <= 0 or count > remaining:
                raise Cloud115RequestError("115 Range 读取超过预算")
        end = min(start + count, self._file_size) - 1
        max_attempts = len(_RETRY_BACKOFFS) + 1
        body = b""
        for attempt in range(max_attempts):
            if attempt == 0 and self._request_delay_range is not None:
                time.sleep(random.uniform(*self._request_delay_range))
            retry_5xx = False
            try:
                with self._client.stream(
                    "GET",
                    self._url,
                    headers={"User-Agent": self._user_agent, "Range": f"bytes={start}-{end}"},
                ) as response:
                    if 500 <= response.status_code < 600 and attempt + 1 < max_attempts:
                        retry_5xx = True
                    else:
                        if response.status_code not in {200, 206}:
                            raise Cloud115RequestError("115 Range 读取失败")
                        content_length = response.headers.get("Content-Length")
                        if remaining is not None and content_length:
                            try:
                                if int(content_length) > remaining:
                                    raise Cloud115RequestError("115 Range 读取超过预算")
                            except ValueError:
                                pass
                        body_buffer = bytearray()
                        for chunk in response.iter_bytes():
                            if remaining is not None and len(body_buffer) + len(chunk) > remaining:
                                raise Cloud115RequestError("115 Range 读取超过预算")
                            body_buffer.extend(chunk)
                        body = bytes(body_buffer)
                        if response.status_code == 206:
                            match = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", "").strip())
                            if match is None:
                                raise Cloud115RequestError("115 Range 响应无效")
                            actual_start, actual_end, actual_total = map(int, match.groups())
                            if (
                                actual_start != start
                                or actual_end < actual_start
                                or actual_end > end
                                or actual_total != self._file_size
                                or len(body) != actual_end - actual_start + 1
                            ):
                                raise Cloud115RequestError("115 Range 响应不一致")
                        elif start != 0 or len(body) != self._file_size:
                            raise Cloud115RequestError("115 未正确支持 Range")
            except httpx.RequestError as exc:
                if attempt + 1 < max_attempts:
                    time.sleep(_RETRY_BACKOFFS[attempt])
                    continue
                raise Cloud115RequestError("115 Range 网络读取失败") from exc
            if retry_5xx:
                time.sleep(_RETRY_BACKOFFS[attempt])
                continue
            break
        if not body:
            raise Cloud115RequestError("115 Range 返回空数据")
        self.fetched_bytes += len(body)
        return body

    def _fetch(self, start: int, requested: int) -> None:
        if start == self._last_fetch_end:
            self._sequential_streak += 1
        else:
            self._sequential_streak = 0
        # 连续顺序读（如打开容器读 moov/MKV/AVI 头部）自动放大块大小减少往返；
        # 一旦发生非连续 seek 立刻回落到 _chunk_size，控制随机抽帧流量。
        effective_chunk = min(
            self._max_sequential_chunk_size,
            self._chunk_size << min(self._sequential_streak, 4),
        )
        count = max(effective_chunk, requested)
        if self._max_fetched_bytes is not None:
            remaining = self._max_fetched_bytes - self.fetched_bytes
            if remaining <= 0:
                raise Cloud115RequestError("115 Range 读取超过预算")
            count = min(count, remaining)
        body = self._request_range(start, count)
        self._buffer = body
        self._buffer_start = start
        self._last_fetch_end = start + len(body)
