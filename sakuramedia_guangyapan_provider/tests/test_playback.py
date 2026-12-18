from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from sakuramedia_guangyapan_provider import playback as playback_module
from sakuramedia_guangyapan_provider.playback import GuangyapanPlayback


@pytest.fixture(autouse=True)
def clear_playback_cache():
    playback_module._CACHE._direct.clear()
    playback_module._CACHE._tasks.clear()
    yield
    playback_module._CACHE._direct.clear()
    playback_module._CACHE._tasks.clear()


class DirectClient:
    def __init__(self) -> None:
        self.calls = 0

    def download_url(self, file_id: str) -> tuple[str, int]:
        self.calls += 1
        return f"https://cdn.example/{self.calls}/{file_id}", 21600


def _media() -> SimpleNamespace:
    return SimpleNamespace(
        storage_ref={"file_id": "2"},
        library=SimpleNamespace(library_id=7),
        media_id=11,
    )


def _context(
    *, delivery: str, method: str = "GET", headers: dict[str, str] | None = None
):
    request = SimpleNamespace(method=method, headers=headers or {})
    return SimpleNamespace(delivery=delivery, request=request)


def test_redirect_reuses_cached_direct_url() -> None:
    client = DirectClient()
    playback = GuangyapanPlayback(client, credential_fingerprint="cache-test")

    first = asyncio.run(
        playback.handle(media=_media(), context=_context(delivery="redirect"))
    )
    second = asyncio.run(
        playback.handle(media=_media(), context=_context(delivery="redirect"))
    )

    assert first.status_code == 302
    assert first.headers["location"] == second.headers["location"]
    assert client.calls == 1


def test_proxy_relays_range_and_head(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_ranges: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_ranges.append(request.headers.get("range", ""))
        return httpx.Response(
            206,
            content=b"0123456789",
            headers={"Content-Range": "bytes 0-9/100", "Accept-Ranges": "bytes"},
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        playback_module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    playback = GuangyapanPlayback(DirectClient(), credential_fingerprint="proxy-test")

    async def run():
        get_response = await playback.handle(
            media=_media(),
            context=_context(delivery="proxy", headers={"range": "bytes=0-9"}),
        )
        body = b"".join([chunk async for chunk in get_response.body_iterator])
        head_response = await playback.handle(
            media=_media(),
            context=_context(delivery="proxy", method="HEAD"),
        )
        return get_response, body, head_response

    get_response, body, head_response = asyncio.run(run())

    assert get_response.status_code == 206
    assert body == b"0123456789"
    assert get_response.headers["content-range"] == "bytes 0-9/100"
    assert head_response.status_code == 206
    assert seen_ranges == ["bytes=0-9", ""]


def test_proxy_relays_416(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            416,
            headers={"Content-Range": "bytes */100"},
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        playback_module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    playback = GuangyapanPlayback(DirectClient(), credential_fingerprint="416-test")

    response = asyncio.run(
        playback.handle(
            media=_media(),
            context=_context(delivery="proxy", headers={"range": "bytes=999-"}),
        )
    )

    assert response.status_code == 416
    assert response.headers["content-range"] == "bytes */100"


def test_proxy_refreshes_url_after_403(monkeypatch: pytest.MonkeyPatch) -> None:
    client = DirectClient()

    def handler(request: httpx.Request) -> httpx.Response:
        if "/1/" in str(request.url):
            return httpx.Response(403, request=request)
        return httpx.Response(
            206,
            content=b"ok",
            headers={"Content-Range": "bytes 0-1/2"},
            request=request,
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        playback_module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    playback = GuangyapanPlayback(client, credential_fingerprint="refresh-test")

    async def run():
        response = await playback.handle(
            media=_media(),
            context=_context(delivery="proxy", headers={"range": "bytes=0-1"}),
        )
        return response, b"".join([chunk async for chunk in response.body_iterator])

    response, body = asyncio.run(run())

    assert response.status_code == 206
    assert body == b"ok"
    assert client.calls == 2


def test_open_source_configures_lane_and_force_refresh() -> None:
    client = DirectClient()
    playback = GuangyapanPlayback(client, credential_fingerprint="source-test")
    media = SimpleNamespace(
        storage_ref={"file_id": "2", "gcid": "abc"},
        library=SimpleNamespace(library_id=7),
        media_id=11,
        file_size_bytes=100,
        content_sha1=None,
    )
    ctx = SimpleNamespace(delivery="proxy", resource_path="", request=SimpleNamespace(method="GET", headers={}))

    source = asyncio.run(playback.open_source(media=media, context=ctx))

    assert source.policy.max_concurrent_requests == 2
    assert source.policy.video_slice_bytes == 16 * 1024 * 1024
    assert source.policy.audio_slice_bytes == 2 * 1024 * 1024
    assert source.policy.cache_capacity_bytes == 32 * 1024 * 1024
    assert source.policy.graceful_drain_seconds == 0.08
    assert source.policy.idle_connection_timeout_seconds == 5.0
    assert source.file_size == 100

    first = asyncio.run(source.resolve_url(False))
    cached = asyncio.run(source.resolve_url(False))
    refreshed = asyncio.run(source.resolve_url(True))

    assert first.url == cached.url == "https://cdn.example/1/2"
    assert refreshed.url == "https://cdn.example/2/2"
    assert client.calls == 2


def test_open_source_sets_expires_at_content_gcid_and_isolates_force_refresh() -> None:
    import threading
    import time

    started_first = threading.Event()
    release_first = threading.Event()

    class BlockingClient:
        def __init__(self) -> None:
            self.calls = 0
            self._lock = threading.Lock()

        def download_url(self, file_id: str) -> tuple[str, int]:
            with self._lock:
                self.calls += 1
                call_id = self.calls
            if call_id == 1:
                started_first.set()
                release_first.wait(timeout=2.0)
            return f"https://cdn.example/{call_id}/{file_id}", 21600

    client = BlockingClient()
    playback = GuangyapanPlayback(client, credential_fingerprint="source-race")
    media = SimpleNamespace(
        storage_ref={"file_id": "2", "gcid": "ref-gcid"},
        library=SimpleNamespace(library_id=7),
        media_id=11,
        file_size_bytes=100,
        content_sha1=None,
        content_gcid="media-gcid",
    )
    ctx = SimpleNamespace(
        delivery="proxy",
        resource_path="",
        request=SimpleNamespace(method="GET", headers={}),
    )

    async def run():
        source = await playback.open_source(media=media, context=ctx)
        assert source.identity[-1] == "media-gcid"
        first_task = asyncio.create_task(source.resolve_url(False))
        while not started_first.is_set():
            await asyncio.sleep(0.005)
        refreshed = await source.resolve_url(True)
        release_first.set()
        first = await first_task
        return first, refreshed

    before = time.time()
    first, refreshed = asyncio.run(run())
    assert first.url == "https://cdn.example/1/2"
    assert refreshed.url == "https://cdn.example/2/2"
    assert first.expires_at is not None and first.expires_at > before + 20000
    assert refreshed.expires_at is not None and refreshed.expires_at > before + 20000
    assert client.calls == 2
