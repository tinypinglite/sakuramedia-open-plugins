from __future__ import annotations

import httpx
import pytest
from sakuramedia_115_provider import range_reader
from sakuramedia_115_provider.exceptions import Cloud115RequestError


class _Chunks(httpx.SyncByteStream):
    def __iter__(self):
        yield b"123456"
        yield b"789012"

    def close(self) -> None:
        pass


def test_range_reader_rejects_full_response_that_exceeds_budget(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["range"] == "bytes=0-0"
        return httpx.Response(200, stream=_Chunks(), request=request)

    real_client = httpx.Client

    def build_client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(range_reader.httpx, "Client", build_client)
    reader = range_reader.Cloud115RangeReader(
        "https://direct.example/file",
        user_agent="fixed-ua",
        file_size_bytes=12,
        chunk_size=1,
        max_fetched_bytes=10,
    )

    with pytest.raises(Cloud115RequestError, match="预算"):
        reader.read(1)

    reader.close()


def test_range_reader_delays_every_configured_request(monkeypatch) -> None:
    request_ranges: list[str] = []
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_range = request.headers["range"]
        request_ranges.append(request_range)
        if request_range == "bytes=0-1":
            return httpx.Response(
                206,
                content=b"a",
                headers={"Content-Range": "bytes 0-0/2"},
                request=request,
            )
        assert request_range == "bytes=1-1"
        return httpx.Response(
            206,
            content=b"b",
            headers={"Content-Range": "bytes 1-1/2"},
            request=request,
        )

    real_client = httpx.Client

    def build_client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(range_reader.httpx, "Client", build_client)
    monkeypatch.setattr(range_reader.random, "uniform", lambda low, high: 3.0)
    monkeypatch.setattr(range_reader.time, "sleep", delays.append)
    reader = range_reader.Cloud115RangeReader(
        "https://direct.example/file",
        user_agent="fixed-ua",
        file_size_bytes=2,
        chunk_size=1,
        request_delay_range=(2.0, 4.0),
    )

    assert reader.read(2) == b"ab"
    assert request_ranges == ["bytes=0-1", "bytes=1-1"]
    assert delays == [3.0, 3.0]

    reader.close()


def test_range_reader_retries_transient_5xx_and_network_errors(monkeypatch) -> None:
    attempts = {"count": 0}
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.ReadTimeout("timeout", request=request)
        if attempts["count"] == 2:
            return httpx.Response(502, request=request)
        return httpx.Response(
            206,
            content=b"ok",
            headers={"Content-Range": "bytes 0-1/2"},
            request=request,
        )

    real_client = httpx.Client

    def build_client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(range_reader.httpx, "Client", build_client)
    monkeypatch.setattr(range_reader.time, "sleep", sleeps.append)
    reader = range_reader.Cloud115RangeReader(
        "https://direct.example/file",
        user_agent="fixed-ua",
        file_size_bytes=2,
        chunk_size=2,
    )

    assert reader.read(2) == b"ok"
    assert attempts["count"] == 3
    assert sleeps == [0.5, 1.0]
    reader.close()


def test_range_reader_exhausts_retries_and_avoids_double_delay_with_budget(
    monkeypatch,
) -> None:
    sleeps: list[float] = []

    def always_502(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, request=request)

    real_client = httpx.Client
    monkeypatch.setattr(
        range_reader.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(always_502), **kwargs),
    )
    monkeypatch.setattr(range_reader.random, "uniform", lambda _low, _high: 3.0)
    monkeypatch.setattr(range_reader.time, "sleep", sleeps.append)

    reader = range_reader.Cloud115RangeReader(
        "https://direct.example/file",
        user_agent="fixed-ua",
        file_size_bytes=4,
        chunk_size=2,
        max_fetched_bytes=2,
        request_delay_range=(2.0, 4.0),
    )
    with pytest.raises(Cloud115RequestError, match="读取失败"):
        reader.read(2)
    # 仅首轮前按 request_delay_range 休眠一次，后续两次重试只按 _RETRY_BACKOFFS 休眠
    assert sleeps == [3.0, 0.5, 1.0]
    assert reader.fetched_bytes == 0
    reader.close()

    sleeps.clear()
    attempts = {"count": 0}

    def timeout_then_ok(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(
            206,
            content=b"xy",
            headers={"Content-Range": "bytes 0-1/4"},
            request=request,
        )

    monkeypatch.setattr(
        range_reader.httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(timeout_then_ok), **kwargs
        ),
    )
    ok_reader = range_reader.Cloud115RangeReader(
        "https://direct.example/file",
        user_agent="fixed-ua",
        file_size_bytes=4,
        chunk_size=2,
        max_fetched_bytes=2,
        request_delay_range=(2.0, 4.0),
    )
    assert ok_reader.read(2) == b"xy"
    assert ok_reader.fetched_bytes == 2
    assert sleeps == [3.0, 0.5]
    ok_reader.close()


def test_range_reader_read_range_and_sequential_chunk_ramp_up(monkeypatch) -> None:
    payload = bytes(range(256))
    seen_ranges: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers["range"]
        seen_ranges.append(rng)
        start_s, end_s = rng.removeprefix("bytes=").split("-")
        start, end = int(start_s), int(end_s)
        chunk = payload[start : end + 1]
        return httpx.Response(
            206,
            content=chunk,
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
            request=request,
        )

    real_client = httpx.Client
    monkeypatch.setattr(
        range_reader.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    reader = range_reader.Cloud115RangeReader(
        "https://direct.example/file",
        user_agent="fixed-ua",
        file_size_bytes=len(payload),
        chunk_size=4,
        max_sequential_chunk_size=16,
    )
    try:
        # read_range 严格按精确区间拉取，不放大块
        assert reader.read_range(10, 3) == payload[10:13]
        assert seen_ranges[-1] == "bytes=10-12"

        # 顺序 read 连续拉取时块大小按 4 -> 8 -> 16 递增，seek 后立刻回落到 4
        assert reader.read(4) == payload[0:4]
        assert reader.read(8) == payload[4:12]
        assert reader.read(16) == payload[12:28]
        reader.seek(100)
        assert reader.read(4) == payload[100:104]
        assert seen_ranges[1:] == [
            "bytes=0-3",
            "bytes=4-11",
            "bytes=12-27",
            "bytes=100-103",
        ]
    finally:
        reader.close()
