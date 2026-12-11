"""关键帧抽帧的离线单测：用 PyAV 现造一段小视频，验证偏移唯一且落在关键帧上。"""

from __future__ import annotations

import io
from pathlib import Path

import av
import pytest
from PIL import Image

from sakuramedia_guangyapan_provider.pyav_tools import (
    _thumbnail_dimensions,
    generate_thumbnails,
)


class BytesReader(io.BytesIO):
    """把内存里的 mp4 当成远端读取器喂给 PyAV。"""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.file_size = len(data)
        self.fetched_bytes = 0
        self.exact_calls: list[tuple[int, int]] = []

    def read_range(self, start: int, length: int) -> bytes:
        chunk = self.getvalue()[start : start + length]
        self.exact_calls.append((start, len(chunk)))
        self.fetched_bytes += len(chunk)
        return chunk

    def __enter__(self) -> "BytesReader":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def build_video(
    *,
    frames: int,
    keyframe_interval: int,
    fps: int = 10,
    width: int = 160,
    height: int = 120,
    container_format: str = "mp4",
    movflags: str | None = None,
    bframes: int = 0,
    tmp_path: Path | None = None,
) -> bytes:
    open_options = {"movflags": movflags} if movflags else {}
    target_file = tmp_path / "sample.mp4" if (movflags and tmp_path is not None) else None
    buffer = io.BytesIO()
    container = av.open(
        str(target_file) if target_file is not None else buffer,
        mode="w",
        format=container_format,
        options=open_options,
    )
    stream = container.add_stream("libx264", rate=fps)
    stream.width = width
    stream.height = height
    stream.pix_fmt = "yuv420p"
    stream.options = {"g": str(keyframe_interval), "bf": str(bframes)}
    for index in range(frames):
        image = Image.new("RGB", (width, height), (index * 4 % 256, index * 2 % 256, 40))
        frame = av.VideoFrame.from_image(image)
        frame.pts = index
        for packet in stream.encode(frame):
            container.mux(packet)
    for packet in stream.encode():
        container.mux(packet)
    container.close()
    return target_file.read_bytes() if target_file is not None else buffer.getvalue()


@pytest.mark.parametrize("keyframe_interval", [10, 30])
def test_thumbnail_offsets_are_unique_and_keyframe_aligned(
    tmp_path: Path, keyframe_interval: int
) -> None:
    data = build_video(frames=50, keyframe_interval=keyframe_interval)
    workspace = tmp_path / "ws"
    workspace.mkdir()

    artifacts = generate_thumbnails(
        reader_factory=lambda: BytesReader(data),
        duration_seconds=5,
        interval_seconds=1,
        workspace=workspace,
    )

    offsets = [offset for offset, _path in artifacts]
    assert offsets, "至少应产出一张缩略图"
    assert len(offsets) == len(set(offsets)), offsets
    assert offsets == sorted(offsets), offsets
    assert all(0 <= offset <= 6 for offset in offsets), offsets
    for offset, relative_path in artifacts:
        assert workspace.joinpath(relative_path).is_file()
        assert relative_path == f"thumbnail-{offset}.webp"


def test_short_gop_matches_nominal_grid(tmp_path: Path) -> None:
    """1 秒一个关键帧、1 秒抽样 → 每个标称点都能拿到自己的关键帧。"""

    data = build_video(frames=50, keyframe_interval=10)
    workspace = tmp_path / "ws"
    workspace.mkdir()

    artifacts = generate_thumbnails(
        reader_factory=lambda: BytesReader(data),
        duration_seconds=5,
        interval_seconds=1,
        workspace=workspace,
    )

    assert [offset for offset, _ in artifacts] == [0, 1, 2, 3, 4]


def test_long_gop_still_produces_unique_frames(tmp_path: Path) -> None:
    """3 秒一个关键帧、1 秒抽样 → 命中同一关键帧时向前回退，偏移仍然唯一。"""

    data = build_video(frames=60, keyframe_interval=30)
    workspace = tmp_path / "ws"
    workspace.mkdir()

    artifacts = generate_thumbnails(
        reader_factory=lambda: BytesReader(data),
        duration_seconds=6,
        interval_seconds=1,
        workspace=workspace,
    )

    offsets = [offset for offset, _ in artifacts]
    assert len(offsets) == len(set(offsets)), offsets
    assert offsets == sorted(offsets)
    assert len(offsets) >= 2, offsets


@pytest.mark.parametrize("movflags", [None, "+faststart"])
def test_mp4_exact_fast_path_handles_moov_at_head_and_tail_with_bframes(
    tmp_path: Path, movflags: str | None
) -> None:
    data = build_video(
        frames=50,
        keyframe_interval=10,
        width=800,
        height=600,
        movflags=movflags,
        bframes=3,
        tmp_path=tmp_path,
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    stats: dict[str, object] = {}
    reader_holder: list[BytesReader] = []

    def make_reader() -> BytesReader:
        reader = BytesReader(data)
        reader_holder.append(reader)
        return reader

    artifacts = generate_thumbnails(
        reader_factory=make_reader,
        duration_seconds=0,  # 同时验证从 moov mdhd 单遍解析时长
        interval_seconds=1,
        workspace=workspace,
        stats_out=stats,
    )

    assert stats["mode"] == "mp4_exact"
    assert stats["duration_seconds"] == 5
    assert [offset for offset, _ in artifacts] == [0, 1, 2, 3, 4]
    assert reader_holder[0].exact_calls, "应通过精确 Range 拉取 moov 和关键帧"
    with Image.open(workspace / artifacts[0][1]) as img:
        assert img.format == "WEBP"
        assert img.size == (480, 360)  # 800x600 保持 4:3 宽高比


def test_long_gop_falls_back_to_pyav_mode(tmp_path: Path) -> None:
    data = build_video(frames=60, keyframe_interval=30, bframes=2)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    stats: dict[str, object] = {}

    artifacts = generate_thumbnails(
        reader_factory=lambda: BytesReader(data),
        duration_seconds=6,
        interval_seconds=1,
        workspace=workspace,
        stats_out=stats,
    )

    assert stats["mode"] == "pyav"
    offsets = [offset for offset, _ in artifacts]
    assert len(offsets) == len(set(offsets))
    assert offsets == sorted(offsets)
    assert len(offsets) >= 4


def test_mkv_falls_back_to_pyav_single_keyframe_path(tmp_path: Path) -> None:
    data = build_video(
        frames=40,
        keyframe_interval=10,
        container_format="matroska",
        bframes=2,
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    stats: dict[str, object] = {}

    artifacts = generate_thumbnails(
        reader_factory=lambda: BytesReader(data),
        duration_seconds=4,
        interval_seconds=1,
        workspace=workspace,
        stats_out=stats,
    )

    assert stats["mode"] == "pyav"
    assert [offset for offset, _ in artifacts] == [0, 1, 2, 3]
    for _offset, rel in artifacts:
        with Image.open(workspace / rel) as img:
            assert img.format == "WEBP"
            assert img.size == (160, 120)  # 不放大


def test_thumbnail_dimensions_preserve_aspect_without_upscaling() -> None:
    assert _thumbnail_dimensions(1920, 1080) == (640, 360)
    assert _thumbnail_dimensions(3840, 2160) == (640, 360)
    assert _thumbnail_dimensions(4320, 2160) == (640, 320)
    assert _thumbnail_dimensions(1440, 1080) == (480, 360)
    assert _thumbnail_dimensions(320, 240) == (320, 240)
