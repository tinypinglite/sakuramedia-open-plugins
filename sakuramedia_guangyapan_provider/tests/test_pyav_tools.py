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
    open_container,
    probe_video,
)


class BytesReader(io.BytesIO):
    """把内存里的 mp4 当成远端读取器喂给 PyAV。"""

    def __init__(self, data: bytes, *, host: str = "edge01.example.com") -> None:
        super().__init__(data)
        self.file_size = len(data)
        self.current_host = host
        self.fetched_bytes = 0
        self.exact_calls: list[tuple[int, int]] = []
        self.was_closed = False

    def read_range(self, start: int, length: int) -> bytes:
        chunk = self.getvalue()[start : start + length]
        self.exact_calls.append((start, len(chunk)))
        self.fetched_bytes += len(chunk)
        return chunk

    def close(self) -> None:
        self.was_closed = True
        super().close()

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


def test_mp4_exact_multi_host_splits_work_sorts_offsets_and_closes_extra_readers(
    tmp_path: Path,
) -> None:
    data = build_video(frames=250, keyframe_interval=10, movflags="+faststart", tmp_path=tmp_path)
    baseline_ws = tmp_path / "baseline"
    baseline_ws.mkdir()
    baseline = generate_thumbnails(
        reader_factory=lambda: BytesReader(data, host="sh01-httpdown.guangyacdn.com"),
        duration_seconds=25,
        interval_seconds=1,
        workspace=baseline_ws,
    )

    workspace = tmp_path / "ws"
    workspace.mkdir()
    stats: dict[str, object] = {}
    primary = BytesReader(data, host="sh01-httpdown.guangyacdn.com")
    extras = [
        BytesReader(data, host="sh02-httpdown.guangyacdn.com"),
        BytesReader(data, host="sh03-httpdown.guangyacdn.com"),
    ]
    seen_primary_hosts: list[str] = []

    def extra_factory(primary_host: str) -> list[BytesReader]:
        seen_primary_hosts.append(primary_host)
        return extras

    artifacts = generate_thumbnails(
        reader_factory=lambda: primary,
        extra_readers_factory=extra_factory,
        duration_seconds=25,
        interval_seconds=1,
        workspace=workspace,
        stats_out=stats,
    )

    assert seen_primary_hosts == ["sh01-httpdown.guangyacdn.com"]
    assert stats["mode"] == "mp4_exact"
    assert stats["edge_hosts"] == 3
    assert [offset for offset, _ in artifacts] == [offset for offset, _ in baseline]
    assert len(artifacts) >= 20
    assert stats["fetched_bytes"] == primary.fetched_bytes + sum(r.fetched_bytes for r in extras)
    assert all(r.was_closed for r in extras)
    for _offset, rel in artifacts:
        assert workspace.joinpath(rel).is_file()


def test_mp4_exact_multi_host_fails_over_when_one_edge_reader_errors(
    tmp_path: Path,
) -> None:
    from sakuramedia_guangyapan_provider.exceptions import GuangyapanRequestError

    class FlakyReader(BytesReader):
        def read_range(self, start: int, length: int) -> bytes:
            if len(self.exact_calls) >= 1:
                raise GuangyapanRequestError("edge 503")
            return super().read_range(start, length)

    data = build_video(frames=250, keyframe_interval=10, movflags="+faststart", tmp_path=tmp_path)
    baseline_ws = tmp_path / "baseline"
    baseline_ws.mkdir()
    baseline = generate_thumbnails(
        reader_factory=lambda: BytesReader(data, host="sh01-httpdown.guangyacdn.com"),
        duration_seconds=25,
        interval_seconds=1,
        workspace=baseline_ws,
    )

    workspace = tmp_path / "ws"
    workspace.mkdir()
    primary = BytesReader(data, host="sh01-httpdown.guangyacdn.com")
    flaky = FlakyReader(data, host="sh02-httpdown.guangyacdn.com")
    healthy = BytesReader(data, host="sh03-httpdown.guangyacdn.com")

    artifacts = generate_thumbnails(
        reader_factory=lambda: primary,
        extra_readers_factory=lambda _host: [flaky, healthy],
        duration_seconds=25,
        interval_seconds=1,
        workspace=workspace,
    )

    assert [offset for offset, _ in artifacts] == [offset for offset, _ in baseline]
    assert flaky.was_closed and healthy.was_closed


def test_mp4_exact_multi_host_propagates_when_all_edge_readers_fail(
    tmp_path: Path,
) -> None:
    from sakuramedia_guangyapan_provider.exceptions import GuangyapanRequestError

    class FailAfterFirstFrameReader(BytesReader):
        def read_range(self, start: int, length: int) -> bytes:
            # 允许 moov 与首帧成功，后续拉帧全部报错
            if len(self.exact_calls) >= 3:
                raise GuangyapanRequestError("all edges 503")
            return super().read_range(start, length)

    class AlwaysFailReader(BytesReader):
        def read_range(self, start: int, length: int) -> bytes:
            raise GuangyapanRequestError("extra edge 503")

    data = build_video(frames=250, keyframe_interval=10, movflags="+faststart", tmp_path=tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    primary = FailAfterFirstFrameReader(data, host="sh01-httpdown.guangyacdn.com")
    extra = AlwaysFailReader(data, host="sh02-httpdown.guangyacdn.com")

    with pytest.raises(GuangyapanRequestError):
        generate_thumbnails(
            reader_factory=lambda: primary,
            extra_readers_factory=lambda _host: [extra],
            duration_seconds=25,
            interval_seconds=1,
            workspace=workspace,
        )
    assert extra.was_closed


def _build_mpeg_ps_video(*, frames: int = 50, fps: int = 25, width: int = 160, height: int = 120) -> bytes:
    buffer = io.BytesIO()
    with av.open(buffer, mode="w", format="mpeg") as container:
        stream = container.add_stream("mpeg2video", rate=fps)
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p"
        for index in range(frames):
            image = Image.new("RGB", (width, height), (index * 4 % 256, 80, 40))
            frame = av.VideoFrame.from_image(image)
            frame.pts = index
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return buffer.getvalue()


def test_probe_video_opens_mpeg_ps_with_container_options(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _build_mpeg_ps_video()
    captured_kwargs: list[dict[str, object]] = []
    real_open = av.open

    def spy_open(*args, **kwargs):
        captured_kwargs.append(dict(kwargs))
        return real_open(*args, **kwargs)

    monkeypatch.setattr(av, "open", spy_open)

    probed = probe_video(reader_factory=lambda: BytesReader(data))

    assert probed["video_info"]["videoCodec"] == "mpeg2video"
    assert probed["video_info"]["resolution"] == {"width": 160, "height": 120}
    assert captured_kwargs and "container_options" in captured_kwargs[0]
    assert "options" not in captured_kwargs[0]


def test_open_container_passes_probesize_via_container_options(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _build_mpeg_ps_video(frames=25)
    captured_kwargs: list[dict[str, object]] = []
    real_open = av.open

    def spy_open(*args, **kwargs):
        captured_kwargs.append(dict(kwargs))
        return real_open(*args, **kwargs)

    monkeypatch.setattr(av, "open", spy_open)

    with BytesReader(data) as reader:
        container = open_container(reader)
        try:
            assert container.streams.video[0].codec_context.name == "mpeg2video"
        finally:
            container.close()

    assert captured_kwargs == [{"container_options": {"probesize": str(8 * 1024 * 1024)}}]
