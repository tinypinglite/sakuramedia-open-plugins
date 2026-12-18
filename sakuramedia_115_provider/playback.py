"""115 playback delivery: original-file redirect or local Range relay."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import httpx
from loguru import logger
from starlette.responses import RedirectResponse, Response, StreamingResponse

from src.plugins.provider_protocol import (
    MediaHandle,
    PlaybackContext,
    ProviderOperationError,
)

try:
    from src.plugins.provider_protocol import (
        HttpUrlPlaybackSource,
        PlaybackLanePolicy,
        PlaybackResolvedUrl,
    )
except ImportError:
    HttpUrlPlaybackSource = None  # type: ignore[assignment,misc]
    PlaybackLanePolicy = None  # type: ignore[assignment,misc]
    PlaybackResolvedUrl = None  # type: ignore[assignment,misc]

from .cloud115 import Cloud115Client, Cloud115DirectUrl
from .exceptions import (
    Cloud115AuthError,
    Cloud115Error,
    Cloud115NotFoundError,
    Cloud115RequestError,
    safe_error_message,
)

_BROWSER_USER_AGENT = Cloud115Client.DEFAULT_USER_AGENT
_DIRECT_URL_CACHE_TTL_SECONDS = 10 * 60
_CLOUD115_PLAYBACK_LANE_POLICY = (
    PlaybackLanePolicy(
        max_concurrent_requests=1,
        video_slice_bytes=16 * 1024 * 1024,
        audio_slice_bytes=1 * 1024 * 1024,
        cache_capacity_bytes=32 * 1024 * 1024,
        graceful_drain_seconds=0.2,
        rate_limit_backoff_seconds=3.0,
        retry_delay_seconds=0.4,
        max_attempts=3,
        upstream_timeout_seconds=30.0,
        idle_connection_timeout_seconds=15.0,
        rate_limit_body_marker="115 pmt",
        refresh_on_statuses=frozenset({401, 403, 410}),
    )
    if PlaybackLanePolicy is not None
    else None
)
_PLAYBACK_ATTEMPT_QUERY_KEY = "playback_attempt_id"
_ONE_RANGE = re.compile(r"^bytes=(?:\d+-\d*|\d*-\d+)$")
_RELAY_HEADERS = frozenset(
    {
        "accept-ranges",
        "cache-control",
        "content-disposition",
        "content-length",
        "content-range",
        "etag",
        "last-modified",
    }
)


@dataclass(slots=True)
class _DirectEntry:
    direct: Cloud115DirectUrl
    usable_until: float
    # 服务端原文件代理由 downurl 的 c=2 链接承载；该链接每 URL 只允许 2 路并发。
    slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))


class _PlaybackCache:
    """Bounded, process-local cache. It never writes signed 115 URLs to disk."""

    def __init__(self) -> None:
        self._direct: OrderedDict[tuple[object, ...], _DirectEntry] = OrderedDict()

    def direct_for(self, key: tuple[object, ...]) -> _DirectEntry | None:
        entry = self._direct.get(key)
        if entry is None or entry.usable_until <= time.monotonic():
            self._direct.pop(key, None)
            return None
        self._direct.move_to_end(key)
        return entry

    def put_direct(
        self, key: tuple[object, ...], direct: Cloud115DirectUrl
    ) -> _DirectEntry:
        ttl = float(_DIRECT_URL_CACHE_TTL_SECONDS)
        if direct.expires_at:
            ttl = max(1.0, min(ttl, direct.expires_at - time.time() - 30.0))
        entry = _DirectEntry(direct=direct, usable_until=time.monotonic() + ttl)
        self._direct[key] = entry
        self._direct.move_to_end(key)
        while len(self._direct) > 128:
            self._direct.popitem(last=False)
        return entry

    def discard_direct(self, key: tuple[object, ...]) -> None:
        self._direct.pop(key, None)


_CACHE = _PlaybackCache()


def _playback_attempt_id(context: PlaybackContext) -> str | None:
    value = context.request.query_params.get(_PLAYBACK_ATTEMPT_QUERY_KEY)
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


class _UpstreamStatus(RuntimeError):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class Cloud115Playback:
    def __init__(self, *, device_cookie: str) -> None:
        self._device_cookie = device_cookie
        self._credential_fingerprint = hashlib.sha256(
            device_cookie.encode("utf-8")
        ).hexdigest()

    async def handle(self, *, media: MediaHandle, context: PlaybackContext) -> Response:
        pickcode = self._pickcode(media, operation="playback")
        if context.resource_path:
            raise _provider_error("playback", "source_not_found", "115 播放资源不存在")
        if context.delivery == "redirect":
            user_agent = context.request.headers.get("user-agent")
            if not user_agent:
                raise _provider_error(
                    "playback",
                    "unsupported",
                    "直连播放需要播放器提供 User-Agent",
                )
            return await self._redirect(
                media=media,
                pickcode=pickcode,
                user_agent=user_agent,
            )
        return await self._direct_relay(
            media=media,
            pickcode=pickcode,
            context=context,
        )

    async def open_source(
        self, *, media: MediaHandle, context: PlaybackContext
    ) -> HttpUrlPlaybackSource:
        pickcode = self._pickcode(media, operation="playback")
        if context.resource_path:
            raise _provider_error("playback", "source_not_found", "115 播放资源不存在")

        async def resolve_url(force_refresh: bool) -> PlaybackResolvedUrl:
            key = self._direct_key(
                media=media,
                pickcode=pickcode,
                user_agent=_BROWSER_USER_AGENT,
                attempt_id=None,
            )
            if force_refresh:
                _CACHE.discard_direct(key)
            try:
                _, entry = await self._direct_entry(
                    media=media,
                    pickcode=pickcode,
                    user_agent=_BROWSER_USER_AGENT,
                    attempt_id=None,
                )
            except (ProviderOperationError, Cloud115Error) as exc:
                cause = exc.__cause__
                logger.warning(
                    "115 播放直链解析失败 library_id={} media_id={} error_type={} reason={}",
                    media.library.library_id,
                    media.media_id,
                    type(cause).__name__ if cause is not None else type(exc).__name__,
                    safe_error_message(cause if cause is not None else exc),
                )
                raise
            return PlaybackResolvedUrl(
                url=entry.direct.url,
                headers={
                    "User-Agent": entry.direct.user_agent,
                    "Referer": "https://115.com/",
                },
                expires_at=float(entry.direct.expires_at) if entry.direct.expires_at else None,
                total_size=entry.direct.file_size_bytes or None,
            )

        identity = (
            "cloud115",
            self._credential_fingerprint,
            media.library.library_id,
            media.media_id,
            pickcode,
            media.file_size_bytes,
            media.content_sha1 or (media.storage_ref or {}).get("sha1"),
        )
        return HttpUrlPlaybackSource(
            identity=identity,
            file_size=media.file_size_bytes if media.file_size_bytes > 0 else None,
            content_type=None,
            policy=_CLOUD115_PLAYBACK_LANE_POLICY,
            resolve_url=resolve_url,
        )

    async def _redirect(
        self, *, media: MediaHandle, pickcode: str, user_agent: str
    ) -> Response:
        # redirect 模式后端看不到客户端对 CDN 的真实结果，无法在 403/失效时
        # 主动失效缓存；因此这里不缓存直链，每次播放请求都重新解析，保证
        # 播放器重试能拿到新链接。
        _, entry = await self._direct_entry(
            media=media,
            pickcode=pickcode,
            user_agent=user_agent,
            use_cache=False,
        )
        return RedirectResponse(entry.direct.url, status_code=302)

    def _direct_key(
        self,
        *,
        media: MediaHandle,
        pickcode: str,
        user_agent: str,
        attempt_id: str | None = None,
    ) -> tuple[object, ...]:
        return (
            media.library.library_id,
            media.media_id,
            self._credential_fingerprint,
            pickcode,
            user_agent,
            attempt_id or "",
        )

    async def _direct_entry(
        self,
        *,
        media: MediaHandle,
        pickcode: str,
        user_agent: str,
        attempt_id: str | None = None,
        use_cache: bool = True,
    ) -> tuple[tuple[object, ...], _DirectEntry]:
        key = self._direct_key(
            media=media,
            pickcode=pickcode,
            user_agent=user_agent,
            attempt_id=attempt_id,
        )
        if use_cache:
            entry = _CACHE.direct_for(key)
            if entry is not None:
                return key, entry
        started = time.monotonic()
        logger.info(
            "115 原文件播放地址解析开始 library_id={} media_id={}",
            media.library.library_id,
            media.media_id,
        )
        try:
            # 前台播放脱离后台任务共享的 115 全局节流队列，避免 302 与首包被批处理长时间阻塞。
            async with Cloud115Client(
                self._device_cookie, pace_webapi=False
            ) as client:
                direct = await client.get_download_url(
                    pickcode,
                    user_agent=user_agent,
                )
        except Cloud115Error as exc:
            raise _cloud_error("playback", exc) from exc
        logger.info(
            "115 原文件播放地址解析完成 library_id={} media_id={} elapsed_seconds={:.2f}",
            media.library.library_id,
            media.media_id,
            time.monotonic() - started,
        )
        if use_cache:
            return key, _CACHE.put_direct(key, direct)
        return key, _DirectEntry(direct=direct, usable_until=0.0)

    async def _direct_relay(
        self, *, media: MediaHandle, pickcode: str, context: PlaybackContext
    ) -> Response:
        range_header = context.request.headers.get("range")
        if range_header and _ONE_RANGE.fullmatch(range_header.strip()) is None:
            return Response(status_code=416, headers={"Accept-Ranges": "bytes"})
        # 同一次播放尝试内复用直链（relay 每个 Range 请求都会打进来），
        # 新的播放尝试（前端重试/重新进入播放页会生成新的 attempt id）
        # 使用不同的缓存键，从而强制重新解析。
        attempt_id = _playback_attempt_id(context)
        key, entry = await self._direct_entry(
            media=media,
            pickcode=pickcode,
            user_agent=_BROWSER_USER_AGENT,
            attempt_id=attempt_id,
        )
        for attempt in range(2):
            try:
                return await self._external_relay(
                    url=entry.direct.url,
                    user_agent=entry.direct.user_agent,
                    request=context,
                    lease=entry.slots,
                )
            except _UpstreamStatus as exc:
                if attempt or exc.status_code not in {401, 403}:
                    raise _provider_error(
                        "playback",
                        "unavailable",
                        "115 直链读取失败",
                        retryable=True,
                    ) from exc
                logger.warning(
                    "115 原文件播放地址失效，重新解析 library_id={} media_id={} status={}",
                    media.library.library_id,
                    media.media_id,
                    exc.status_code,
                )
                _CACHE.discard_direct(key)
                _, entry = await self._direct_entry(
                    media=media,
                    pickcode=pickcode,
                    user_agent=_BROWSER_USER_AGENT,
                    attempt_id=attempt_id,
                )
            except Cloud115RequestError as exc:
                raise _provider_error(
                    "playback",
                    "unavailable",
                    "115 直链读取失败",
                    retryable=True,
                ) from exc
        raise AssertionError("unreachable")

    async def _external_relay(
        self,
        *,
        url: str,
        user_agent: str,
        request: PlaybackContext,
        lease: asyncio.Semaphore | None,
        forward_range: bool = True,
    ) -> Response:
        if lease is not None:
            await lease.acquire()
        client = httpx.AsyncClient(
            timeout=30.0,
            trust_env=False,
            follow_redirects=True,
        )
        headers = {"User-Agent": user_agent, "Accept-Encoding": "identity"}
        range_header = request.request.headers.get("range") if forward_range else None
        if range_header:
            headers["Range"] = range_header
        try:
            upstream = await client.send(
                client.build_request(
                    request.request.method,
                    url,
                    headers=headers,
                ),
                stream=True,
            )
        except asyncio.CancelledError:
            await client.aclose()
            if lease is not None:
                lease.release()
            raise
        except httpx.RequestError as exc:
            await client.aclose()
            if lease is not None:
                lease.release()
            raise Cloud115RequestError("115 播放资源网络读取失败") from exc
        accepted_statuses = {200, 206, 416} if forward_range else {200}
        if upstream.status_code not in accepted_statuses:
            status_code = upstream.status_code
            await upstream.aclose()
            await client.aclose()
            if lease is not None:
                lease.release()
            raise _UpstreamStatus(status_code)
        headers = (
            {
                key.title(): value
                for key, value in upstream.headers.items()
                if key.lower() in _RELAY_HEADERS
            }
            if forward_range
            else {"Cache-Control": "no-store"}
        )
        if upstream.status_code == 416 or request.request.method.upper() == "HEAD":
            await upstream.aclose()
            await client.aclose()
            if lease is not None:
                lease.release()
            return Response(
                status_code=upstream.status_code,
                media_type=upstream.headers.get("content-type"),
                headers=headers,
            )

        async def stream():
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            except httpx.RequestError as exc:
                logger.warning(
                    "115 播放流传输中断 resource={} error_type={}",
                    request.resource_path or "original",
                    type(exc).__name__,
                )
                raise
            finally:
                await upstream.aclose()
                await client.aclose()
                if lease is not None:
                    lease.release()

        return StreamingResponse(
            stream(),
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type"),
            headers=headers,
        )

    @staticmethod
    def _pickcode(media: MediaHandle, *, operation: str) -> str:
        storage_ref = media.storage_ref
        if (
            not isinstance(storage_ref, dict)
            or storage_ref.get("kind")
            not in {"cloud115_media", "cloud115_external_media"}
        ):
            raise _provider_error(
                operation,
                "source_not_found",
                "115 媒体引用无效",
            )
        pickcode = storage_ref.get("pickcode")
        if not isinstance(pickcode, str) or not pickcode:
            raise _provider_error(
                operation,
                "source_not_found",
                "115 媒体引用无效",
            )
        return pickcode


def _provider_error(
    operation: str,
    code: str,
    message: str,
    *,
    retryable: bool = False,
) -> ProviderOperationError:
    return ProviderOperationError(
        provider_key="cloud115",
        operation=operation,
        code=code,  # type: ignore[arg-type]
        safe_message=message,
        retryable=retryable,
    )


def _cloud_error(operation: str, exc: Cloud115Error) -> ProviderOperationError:
    if isinstance(exc, Cloud115NotFoundError):
        return _provider_error(operation, "source_not_found", "115 文件不存在")
    if isinstance(exc, Cloud115AuthError):
        return _provider_error(
            operation,
            "authentication_failed",
            "115 登录已失效",
        )
    return _provider_error(
        operation,
        "unavailable",
        "115 服务暂不可用",
        retryable=True,
    )
