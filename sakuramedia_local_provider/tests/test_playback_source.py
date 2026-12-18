from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sakuramedia_local_provider.common import media_ref
from sakuramedia_local_provider.storage import LocalStorageProvider
from starlette.requests import Request

from src.plugins.provider_protocol import (
    LibraryHandle,
    LocalFilePlaybackSource,
    MediaHandle,
    PlaybackContext,
    ProviderOperationError,
)


def _context(resource_path: str = "") -> PlaybackContext:
    req = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    return PlaybackContext(
        request=req,
        resource_path=resource_path,
        delivery="proxy",
        url_for=lambda path: f"/media/1/play/{path}?delivery=proxy",
    )


def test_open_playback_source_returns_local_file_source_and_rejects_subresource(
    tmp_path: Path,
) -> None:
    media_root = tmp_path / "media"
    import_root = tmp_path / "import"
    data_dir = tmp_path / "data"
    media_root.mkdir()
    import_root.mkdir()
    data_dir.mkdir()

    video = media_root / "sample.mp4"
    video.write_bytes(b"0123456789")

    library = LibraryHandle(
        library_id=1,
        provider_key="local",
        provider_config={
            "media_root_path": str(media_root),
            "manual_import_root_path": str(import_root),
        },
    )
    provider = LocalStorageProvider(library=library, data_dir=data_dir)
    media = MediaHandle(
        media_id=9,
        library=library,
        storage_ref=media_ref("sample.mp4"),
        file_name="sample.mp4",
        file_size_bytes=10,
        duration_seconds=0,
    )

    source = asyncio.run(
        provider.open_playback_source(media=media, context=_context())
    )
    assert isinstance(source, LocalFilePlaybackSource)
    assert source.file_path == video.resolve()
    assert source.file_size == 10
    assert source.content_type == "video/mp4"
    assert source.policy.max_concurrent_requests == 2
    assert source.policy.video_slice_bytes == 16 * 1024 * 1024
    assert source.policy.audio_slice_bytes == 2 * 1024 * 1024
    assert source.policy.cache_capacity_bytes == 32 * 1024 * 1024
    assert source.policy.graceful_drain_seconds == 0.08
    assert source.identity[0] == "local"
    assert source.identity[1] == 9

    with pytest.raises(ProviderOperationError) as exc:
        asyncio.run(
            provider.open_playback_source(
                media=media, context=_context(resource_path="extra")
            )
        )
    assert exc.value.code == "unsupported"
