from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest
from sakuramedia_local_provider import merged_playback
from sakuramedia_local_provider.merged_playback import merged_range_requests_response
from starlette.requests import Request


class _MemoryLayout:
    def __init__(self, data: bytes) -> None:
        self._data = data

    @property
    def total_size(self) -> int:
        return len(self._data)

    def resolve_range(self, start: int, end: int):
        return [("mem", self._data[start:end], 0, 0)]


def _request(range_header: str | None = None, *, method: str = "GET") -> Request:
    headers = [] if range_header is None else [(b"range", range_header.encode())]
    return Request({"type": "http", "method": method, "headers": headers})


async def _body(response) -> bytes:
    return b"".join([chunk async for chunk in response.body_iterator])


def test_merged_range_response_returns_full_layout() -> None:
    response = merged_range_requests_response(
        _request(), _MemoryLayout(b"abcdefghij"), "video/mp4"
    )

    assert response.status_code == 200
    assert response.headers["content-length"] == "10"
    assert asyncio.run(_body(response)) == b"abcdefghij"


def test_merged_range_response_returns_requested_range() -> None:
    response = merged_range_requests_response(
        _request("bytes=2-5"), _MemoryLayout(b"abcdefghij"), "video/mp4"
    )

    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 2-5/10"
    assert asyncio.run(_body(response)) == b"cdef"


def test_merged_range_response_clamps_end_beyond_file_size() -> None:
    response = merged_range_requests_response(
        _request("bytes=5-999"), _MemoryLayout(b"abcdefghij"), "video/mp4"
    )

    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 5-9/10"
    assert response.headers["content-length"] == "5"
    assert asyncio.run(_body(response)) == b"fghij"


def test_merged_range_response_supports_suffix_range() -> None:
    response = merged_range_requests_response(
        _request("bytes=-3"), _MemoryLayout(b"abcdefghij"), "video/mp4"
    )

    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 7-9/10"
    assert asyncio.run(_body(response)) == b"hij"


def test_merged_range_response_supports_head_without_body() -> None:
    response = merged_range_requests_response(
        _request("bytes=2-5", method="HEAD"), _MemoryLayout(b"abcdefghij"), "video/mp4"
    )

    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 2-5/10"
    assert response.headers["content-length"] == "4"
    assert response.body == b""


def test_merged_range_response_rejects_invalid_range() -> None:
    response = merged_range_requests_response(
        _request("bytes=10-11"), _MemoryLayout(b"abcdefghij"), "video/mp4"
    )

    assert response.status_code == 416
    assert response.headers["content-range"] == "bytes */10"


def test_build_layout_parses_concurrently_outside_cache_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged_playback._cache.clear()
    files = [tmp_path / f"part-{idx}.mp4" for idx in range(4)]
    for path in files:
        path.write_bytes(b"mp4")

    barrier = threading.Barrier(2, timeout=2.0)
    entered = threading.local()

    def fake_parse(path: str):
        if not getattr(entered, "seen", False):
            entered.seen = True
            barrier.wait()
        return path

    monkeypatch.setattr(merged_playback, "parse_file", fake_parse)
    monkeypatch.setattr(
        merged_playback,
        "build_merged_layout",
        lambda parsed: _MemoryLayout(",".join(parsed).encode()),
    )

    results: list[object] = []
    errors: list[BaseException] = []

    def worker(entries: list[tuple[int, Path]]) -> None:
        try:
            results.append(merged_playback.build_layout(entries))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    first = threading.Thread(target=worker, args=([(1, files[0]), (2, files[1])],))
    second = threading.Thread(target=worker, args=([(3, files[2]), (4, files[3])],))
    first.start()
    second.start()
    first.join()
    second.join()

    assert errors == []
    assert len(results) == 2
