from __future__ import annotations

import asyncio
from typing import ClassVar

import httpx
import pytest
from sakuramedia_115_provider import cloud115, playback
from sakuramedia_115_provider.cloud115 import (
    Cloud115Client,
    Cloud115DirectUrl,
)
from starlette.requests import Request
from starlette.responses import Response

from src.plugins.provider_protocol import LibraryHandle, MediaHandle, PlaybackContext


class FakeClient:
    download_user_agents: ClassVar[list[str]] = []
    client_pace_webapi: ClassVar[list[bool | None]] = []

    def __init__(
        self,
        _cookie: str,
        *,
        user_agent: str | None = None,
        pace_webapi: bool | None = None,
        **_kwargs,
    ) -> None:
        self.user_agent = user_agent
        type(self).client_pace_webapi.append(pace_webapi)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def get_download_url(
        self, _pickcode: str, *, user_agent: str
    ) -> Cloud115DirectUrl:
        type(self).download_user_agents.append(user_agent)
        return Cloud115DirectUrl(
            "f", "movie.mp4", 10, "sha", "pc", "https://direct/file", user_agent, 0
        )


def _media(media_id: int = 1) -> MediaHandle:
    library = LibraryHandle(1, "cloud115", {}, "123")
    return MediaHandle(
        media_id=media_id,
        library=library,
        storage_ref={
            "version": 1,
            "kind": "cloud115_media",
            "pickcode": "pc",
            "fid": "f",
            "parent_cid": "p",
            "name": "movie.mp4",
            "size_bytes": 10,
            "sha1": "sha",
            "is_dir": False,
        },
        file_name="movie.mp4",
        file_size_bytes=10,
        duration_seconds=0,
    )


def _context(
    *,
    delivery: str,
    range_header: str | None = None,
    resource_path: str = "",
    user_agent: str = "player-ua",
    attempt_id: str | None = None,
) -> PlaybackContext:
    headers = [(b"user-agent", user_agent.encode())]
    if range_header:
        headers.append((b"range", range_header.encode()))
    query_string = f"playback_attempt_id={attempt_id}".encode() if attempt_id else b""
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": headers,
            "query_string": query_string,
        }
    )
    return PlaybackContext(
        request=request,
        resource_path=resource_path,
        delivery=delivery,  # type: ignore[arg-type]
        url_for=lambda path: f"/media/1/play/{path}?delivery=proxy",
    )


def test_proxy_falls_back_to_fixed_ua_range_relay(monkeypatch) -> None:
    FakeClient.download_user_agents.clear()
    FakeClient.client_pace_webapi.clear()
    seen: dict[str, object] = {}

    async def relay(self, *, url, user_agent, request, lease):
        seen.update(
            url=url,
            user_agent=user_agent,
            range=request.request.headers.get("range"),
            lease=lease,
        )
        return Response(status_code=206)

    monkeypatch.setattr(playback, "Cloud115Client", FakeClient)
    monkeypatch.setattr(playback.Cloud115Playback, "_external_relay", relay)
    response = asyncio.run(
        playback.Cloud115Playback(device_cookie="different-cookie").handle(
            media=_media(2),
            context=_context(delivery="proxy", range_header="bytes=0-9"),
        )
    )

    assert response.status_code == 206
    assert seen["url"] == "https://direct/file"
    assert seen["user_agent"] == Cloud115Client.DEFAULT_USER_AGENT
    assert seen["range"] == "bytes=0-9"
    assert FakeClient.download_user_agents == [Cloud115Client.DEFAULT_USER_AGENT]
    assert FakeClient.client_pace_webapi == [False]


def test_external_relay_releases_lease_when_connect_is_cancelled(monkeypatch) -> None:
    closed: list[bool] = []

    class CancelledClient:
        def __init__(self, **_kwargs) -> None:
            pass

        def build_request(self, *_args, **_kwargs):
            return object()

        async def send(self, _request, *, stream: bool) -> None:
            raise asyncio.CancelledError

        async def aclose(self) -> None:
            closed.append(True)

    monkeypatch.setattr(playback.httpx, "AsyncClient", CancelledClient)

    async def call_relay() -> tuple[bool, bool]:
        lease = asyncio.Semaphore(1)
        try:
            await playback.Cloud115Playback(device_cookie="cookie")._external_relay(
                url="https://direct/file",
                user_agent="player-ua",
                request=_context(delivery="proxy"),
                lease=lease,
            )
        except asyncio.CancelledError:
            return True, not lease.locked()
        return False, not lease.locked()

    assert asyncio.run(call_relay()) == (True, True)
    assert closed == [True]


def test_direct_entry_limits_upstream_range_concurrency_to_two() -> None:
    entry = playback._DirectEntry(
        direct=Cloud115DirectUrl(
            file_id="1",
            file_name="a.mp4",
            file_size_bytes=1,
            sha1="",
            pickcode="pc",
            url="https://direct/file",
            user_agent="ua",
            expires_at=0,
        ),
        usable_until=0.0,
    )

    async def probe() -> bool:
        await entry.slots.acquire()
        await entry.slots.acquire()
        locked = entry.slots.locked()
        entry.slots.release()
        entry.slots.release()
        return locked

    assert asyncio.run(probe()) is True


def test_redirect_uses_the_player_user_agent(monkeypatch) -> None:
    FakeClient.download_user_agents.clear()
    FakeClient.client_pace_webapi.clear()
    monkeypatch.setattr(playback, "Cloud115Client", FakeClient)
    response = asyncio.run(
        playback.Cloud115Playback(device_cookie="redirect-cookie").handle(
            media=_media(3), context=_context(delivery="redirect")
        )
    )

    assert response.status_code == 302
    assert response.headers["location"] == "https://direct/file"
    assert FakeClient.download_user_agents == ["player-ua"]
    assert FakeClient.client_pace_webapi == [False]


def test_redirect_uses_downurl_and_bypasses_shared_pacing_queue(monkeypatch) -> None:
    seen_requests: list[tuple[str, str, str]] = []
    client_ua = "Mozilla/5.0; Darwin/10.0; UDown/39.1.0"

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(
            (request.method, str(request.url), request.headers["user-agent"])
        )
        return httpx.Response(200, json={"state": True, "data": "ciphertext"})

    async def should_not_sleep(_delay: float) -> None:
        raise AssertionError("foreground playback must not wait on background pacing")

    shared_queue = {"123456": 200.0}
    monkeypatch.setattr(cloud115, "_WEBAPI_NEXT_REQUEST_AT", shared_queue)
    monkeypatch.setattr(cloud115.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(cloud115.asyncio, "sleep", should_not_sleep)
    monkeypatch.setattr(
        cloud115,
        "decrypt_downurl_payload",
        lambda _value: {
            "f": {
                "file_name": "movie.mp4",
                "file_size": 10,
                "sha1": "sha",
                "pick_code": "pc",
                "url": {"url": "https://cdn.example/downurl.mp4?c=2"},
            }
        },
    )
    real_async_client = cloud115.httpx.AsyncClient
    monkeypatch.setattr(
        cloud115.httpx,
        "AsyncClient",
        lambda **kwargs: real_async_client(
            transport=httpx.MockTransport(handler), **kwargs
        ),
    )

    response = asyncio.run(
        playback.Cloud115Playback(
            device_cookie="UID=123456_R2_x; CID=c; SEID=s"
        ).handle(
            media=_media(4),
            context=_context(delivery="redirect", user_agent=client_ua),
        )
    )

    assert response.status_code == 302
    assert response.headers["location"] == "https://cdn.example/downurl.mp4?c=2"
    assert seen_requests == [
        ("POST", "https://proapi.115.com/app/chrome/downurl", client_ua)
    ]
    assert shared_queue == {"123456": 200.0}


async def _relay_success(self, *, url, user_agent, request, lease, forward_range=True):
    return Response(status_code=206)


def test_redirect_resolves_fresh_url_on_every_request(monkeypatch) -> None:
    FakeClient.download_user_agents.clear()
    FakeClient.client_pace_webapi.clear()
    monkeypatch.setattr(playback, "Cloud115Client", FakeClient)
    player = playback.Cloud115Playback(device_cookie="redirect-fresh-cookie")
    context = _context(delivery="redirect")

    first = asyncio.run(player.handle(media=_media(5), context=context))
    second = asyncio.run(player.handle(media=_media(5), context=context))

    assert first.headers["location"] == "https://direct/file"
    assert second.headers["location"] == "https://direct/file"
    assert FakeClient.download_user_agents == ["player-ua", "player-ua"]
    assert FakeClient.client_pace_webapi == [False, False]


def test_proxy_reuses_direct_url_within_same_attempt(monkeypatch) -> None:
    FakeClient.download_user_agents.clear()
    monkeypatch.setattr(playback, "Cloud115Client", FakeClient)
    monkeypatch.setattr(playback.Cloud115Playback, "_external_relay", _relay_success)
    player = playback.Cloud115Playback(device_cookie="proxy-attempt-cookie")
    context = _context(delivery="proxy", attempt_id="attempt-one")

    first = asyncio.run(player.handle(media=_media(6), context=context))
    second = asyncio.run(player.handle(media=_media(6), context=context))

    assert first.status_code == 206
    assert second.status_code == 206
    assert FakeClient.download_user_agents == [Cloud115Client.DEFAULT_USER_AGENT]


def test_proxy_resolves_new_url_for_new_attempt(monkeypatch) -> None:
    FakeClient.download_user_agents.clear()
    monkeypatch.setattr(playback, "Cloud115Client", FakeClient)
    monkeypatch.setattr(playback.Cloud115Playback, "_external_relay", _relay_success)
    player = playback.Cloud115Playback(device_cookie="proxy-new-attempt-cookie")

    asyncio.run(
        player.handle(
            media=_media(7),
            context=_context(delivery="proxy", attempt_id="attempt-one"),
        )
    )
    asyncio.run(
        player.handle(
            media=_media(7),
            context=_context(delivery="proxy", attempt_id="attempt-two"),
        )
    )

    assert FakeClient.download_user_agents == [
        Cloud115Client.DEFAULT_USER_AGENT,
        Cloud115Client.DEFAULT_USER_AGENT,
    ]


def test_resource_path_is_not_served(monkeypatch) -> None:
    FakeClient.download_user_agents.clear()
    monkeypatch.setattr(playback, "Cloud115Client", FakeClient)
    with pytest.raises(playback.ProviderOperationError) as error:
        asyncio.run(
            playback.Cloud115Playback(device_cookie="resource-cookie").handle(
                media=_media(91),
                context=_context(
                    delivery="proxy",
                    resource_path="hls/old/segment/0.ts",
                ),
            )
        )
    assert error.value.code == "source_not_found"


def test_open_source_configures_single_lane_and_force_refresh(monkeypatch) -> None:
    FakeClient.download_user_agents.clear()
    FakeClient.client_pace_webapi.clear()
    monkeypatch.setattr(playback, "Cloud115Client", FakeClient)
    player = playback.Cloud115Playback(device_cookie="open-source-cookie")

    source = asyncio.run(
        player.open_source(media=_media(101), context=_context(delivery="proxy"))
    )

    assert source.policy.max_concurrent_requests == 1
    assert source.policy.video_slice_bytes == 16 * 1024 * 1024
    assert source.policy.audio_slice_bytes == 1 * 1024 * 1024
    assert source.policy.cache_capacity_bytes == 32 * 1024 * 1024
    assert source.policy.graceful_drain_seconds == 0.2
    assert source.policy.rate_limit_backoff_seconds == 3.0
    assert source.policy.rate_limit_body_marker == "115 pmt"
    assert source.policy.idle_connection_timeout_seconds == 15.0

    first = asyncio.run(source.resolve_url(False))
    cached = asyncio.run(source.resolve_url(False))
    refreshed = asyncio.run(source.resolve_url(True))

    assert first.url == cached.url == refreshed.url == "https://direct/file"
    assert first.headers["Referer"] == "https://115.com/"
    assert first.headers["User-Agent"] == Cloud115Client.DEFAULT_USER_AGENT
    assert len(FakeClient.download_user_agents) == 2
