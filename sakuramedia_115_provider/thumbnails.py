"""115 原文件缩略图抽帧（严格单连接 HTTP Range）。

- 常规 MP4（H.264 / HEVC）：一次性解析 `moov` 拿到全部目标关键帧的精确字节偏移与长度，
  主线程严格单连接顺序拉取精确 Range（1 请求/帧、零多读），单解码线程并行完成解码、
  libswscale 缩放与 WebP 编码；
- 非 MP4（MKV / AVI / WMV 等）、分片 MP4 或长 GOP 文件：回退 PyAV 容器单关键帧抽帧，
  首关键帧即 flush 避免 B 帧重排拖入后续帧与音频流量。
"""

from __future__ import annotations

import bisect
import queue
import struct
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .exceptions import Cloud115Error, Cloud115RequestError
from .merged_mp4 import _Mdhd, _Mvhd, _parse_boxes_bytes, _parse_track

_THUMBNAIL_WIDTH = 640
_THUMBNAIL_HEIGHT = 360
_THUMBNAIL_QUALITY = 82
_MAX_FRAME_STEPS = 600  # 单个采样点最多解码多少帧，防止坏文件卡死

_MP4_TOP_BOX_SIGNATURES = frozenset({b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip", b"pdin"})
_MP4_HEAD_PROBE_BYTES = 64 * 1024
_MP4_MAX_TOP_BOXES = 64
_MP4_MAX_MOOV_BYTES = 64 * 1024 * 1024
_MP4_KEYFRAME_COVERAGE_THRESHOLD = 0.90
_MP4_DECODE_QUEUE_SIZE = 4
_MP4_CODEC_BOXES: dict[str, tuple[str, str]] = {
    "avc1": ("h264", "avcC"),
    "avc3": ("h264", "avcC"),
    "hvc1": ("hevc", "hvcC"),
    "hev1": ("hevc", "hvcC"),
}


@dataclass(frozen=True)
class _Mp4Keyframe:
    pts_seconds: float
    byte_offset: int
    byte_size: int


@dataclass(frozen=True)
class _Mp4KeyframeIndex:
    codec_name: str
    extradata: bytes
    duration_seconds: int
    keyframes: tuple[_Mp4Keyframe, ...]


def _thumbnail_dimensions(width: int, height: int) -> tuple[int, int]:
    """保持原宽高比且不放大，与 Pillow `Image.thumbnail((640, 360))` 几何语义一致。"""
    if width <= 0 or height <= 0:
        return _THUMBNAIL_WIDTH, _THUMBNAIL_HEIGHT
    if width <= _THUMBNAIL_WIDTH and height <= _THUMBNAIL_HEIGHT:
        return width, height
    scale = min(_THUMBNAIL_WIDTH / width, _THUMBNAIL_HEIGHT / height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _save_thumbnail_frame(frame: Any, destination: Path) -> bool:
    """用 libswscale 直接按目标尺寸转 RGB24 后写 WebP，省去全尺寸 RGB 转换与 Pillow 缩放开销。"""
    target_w, target_h = _thumbnail_dimensions(int(frame.width or 0), int(frame.height or 0))
    image = frame.reformat(width=target_w, height=target_h, format="rgb24").to_image()
    try:
        image.save(
            destination,
            format="WEBP",
            quality=_THUMBNAIL_QUALITY,
            method=4,
        )
    finally:
        image.close()
    return destination.is_file() and destination.stat().st_size > 0


def _reader_file_size(reader: Any) -> int | None:
    size = getattr(reader, "file_size", None)
    if isinstance(size, int) and size > 0:
        return size
    try:
        current = reader.tell()
        end = reader.seek(0, 2)
        reader.seek(current)
    except Exception:  # noqa: BLE001 - 非可探长读取器直接回退 PyAV
        return None
    return int(end) if isinstance(end, int) and end > 0 else None


def _read_exact(reader: Any, offset: int, length: int) -> bytes:
    if hasattr(reader, "read_range"):
        return reader.read_range(offset, length)
    reader.seek(offset)
    return reader.read(length)


def _load_mp4_moov(reader: Any, file_size: int) -> bytes | None:
    """只读顶层 box 头跳过 mdat，按精确大小拉取完整 moov；非 MP4 或分片 MP4 返回 None。"""
    head = _read_exact(reader, 0, min(_MP4_HEAD_PROBE_BYTES, file_size))
    if len(head) < 8 or head[4:8] not in _MP4_TOP_BOX_SIGNATURES:
        return None

    pos = 0
    for _ in range(_MP4_MAX_TOP_BOXES):
        if pos + 8 > file_size:
            return None
        if pos + 16 <= len(head):
            header = head[pos : pos + 16]
        else:
            header = _read_exact(reader, pos, min(16, file_size - pos))
        if len(header) < 8:
            return None
        size, btype = struct.unpack(">I4s", header[:8])
        header_len = 8
        if size == 1:
            if len(header) < 16:
                return None
            (size,) = struct.unpack(">Q", header[8:16])
            header_len = 16
        elif size == 0:
            size = file_size - pos
        if size < header_len or pos + size > file_size:
            return None
        if btype == b"moof":
            return None
        if btype == b"moov":
            if size > _MP4_MAX_MOOV_BYTES:
                return None
            end = pos + size
            if end <= len(head):
                return head[pos:end]
            if pos < len(head):
                return head[pos:] + _read_exact(reader, len(head), end - len(head))
            return _read_exact(reader, pos, size)
        pos += size
    return None


def _parse_elst_shift(
    moov: bytes,
    trak_box: Any,
    *,
    track_timescale: int,
    mvhd_timescale: int,
) -> float | None:
    """解析常见 0–2 条 edit list 偏移；复杂多段剪辑返回 None 交由 PyAV 处理。"""
    trak_kids = {b.type: b for b in _parse_boxes_bytes(moov, trak_box.payload_start, trak_box.end)}
    edts = trak_kids.get("edts")
    if edts is None:
        return 0.0
    edts_kids = {b.type: b for b in _parse_boxes_bytes(moov, edts.payload_start, edts.end)}
    elst = edts_kids.get("elst")
    if elst is None:
        return 0.0
    payload = moov[elst.payload_start : elst.end]
    if len(payload) < 8:
        return None
    version = payload[0]
    (entry_count,) = struct.unpack(">I", payload[4:8])
    if entry_count == 0:
        return 0.0
    if entry_count > 2:
        return None
    entry_fmt = ">Qqhh" if version == 1 else ">Iihh"
    entry_size = struct.calcsize(entry_fmt)
    if len(payload) < 8 + entry_count * entry_size:
        return None
    entries = [
        struct.unpack_from(entry_fmt, payload, 8 + i * entry_size) for i in range(entry_count)
    ]
    if any(rate_int != 1 for _, _, rate_int, _ in entries):
        return None
    if entry_count == 1:
        _seg_dur, media_time, _, _ = entries[0]
        if media_time < 0:
            return None
        return -media_time / track_timescale
    first_seg_dur, first_media_time, _, _ = entries[0]
    _second_seg_dur, second_media_time, _, _ = entries[1]
    if first_media_time != -1 or second_media_time < 0 or mvhd_timescale <= 0:
        return None
    return (first_seg_dur / mvhd_timescale) - (second_media_time / track_timescale)


def _parse_signed_ctts(moov: bytes, trak_box: Any) -> list[tuple[int, int]]:
    """按 box version 正确解析 ctts（v0 无符号、v1 有符号）。"""
    trak_kids = {b.type: b for b in _parse_boxes_bytes(moov, trak_box.payload_start, trak_box.end)}
    mdia = trak_kids.get("mdia")
    if mdia is None:
        return []
    mdia_kids = {b.type: b for b in _parse_boxes_bytes(moov, mdia.payload_start, mdia.end)}
    minf = mdia_kids.get("minf")
    if minf is None:
        return []
    minf_kids = {b.type: b for b in _parse_boxes_bytes(moov, minf.payload_start, minf.end)}
    stbl = minf_kids.get("stbl")
    if stbl is None:
        return []
    stbl_kids = {b.type: b for b in _parse_boxes_bytes(moov, stbl.payload_start, stbl.end)}
    ctts = stbl_kids.get("ctts")
    if ctts is None:
        return []
    payload = moov[ctts.payload_start : ctts.end]
    if len(payload) < 8:
        return []
    fmt = ">Ii" if payload[0] == 1 else ">II"
    (entry_count,) = struct.unpack(">I", payload[4:8])
    max_entries = min(entry_count, (len(payload) - 8) // 8)
    return [struct.unpack_from(fmt, payload, 8 + i * 8) for i in range(max_entries)]


def _parse_codec_extradata(stsd: bytes) -> tuple[str, bytes] | None:
    if len(stsd) < 16:
        return None
    (entry_count,) = struct.unpack(">I", stsd[12:16])
    if entry_count != 1:
        return None
    entries = _parse_boxes_bytes(stsd, 16, len(stsd))
    if not entries:
        return None
    entry = entries[0]
    codec_spec = _MP4_CODEC_BOXES.get(entry.type)
    if codec_spec is None or entry.end < entry.payload_start + 78:
        return None
    codec_name, config_box = codec_spec
    for sub in _parse_boxes_bytes(stsd, entry.payload_start + 78, entry.end):
        if sub.type == config_box:
            extradata = stsd[sub.payload_start : sub.end]
            if extradata:
                return codec_name, extradata
    return None


def _parse_mp4_keyframe_index(moov: bytes, file_size: int) -> _Mp4KeyframeIndex | None:
    """从 moov 解析主视频轨的全部关键帧 (pts_seconds, byte_offset, byte_size)。"""
    top = _parse_boxes_bytes(moov)
    if not top or top[0].type != "moov":
        return None
    moov_box = top[0]
    mvhd_timescale = 0
    video_candidates: list[tuple[Any, Any, str, bytes]] = []
    for child in _parse_boxes_bytes(moov, moov_box.payload_start, moov_box.end):
        if child.type == "mvex":
            return None
        if child.type == "mvhd":
            mvhd_raw = moov[child.payload_start - child.header_len : child.end]
            if len(mvhd_raw) >= 24:
                mvhd_timescale = _Mvhd(mvhd_raw).timescale()
        elif child.type == "trak":
            track = _parse_track(moov, child)
            if track is None or track.kind != "video" or track.sample_count <= 0:
                continue
            codec_info = _parse_codec_extradata(track.stsd)
            if codec_info is None:
                continue
            video_candidates.append((child, track, codec_info[0], codec_info[1]))

    if not video_candidates:
        return None

    # 跳过封面图（sample_count=1）等附属视频轨，选择帧数最多的主视频轨
    trak_box, track, codec_name, extradata = max(
        video_candidates, key=lambda item: item[1].sample_count
    )
    if (
        not track.stss
        or not track.stsc
        or not track.chunk_offsets
        or not track.stts
        or len(track.sample_sizes) != track.sample_count
    ):
        return None

    mdhd = _Mdhd(track.mdhd)
    track_timescale = mdhd.timescale()
    if track_timescale <= 0:
        return None
    time_shift = _parse_elst_shift(
        moov,
        trak_box,
        track_timescale=track_timescale,
        mvhd_timescale=mvhd_timescale,
    )
    if time_shift is None:
        return None

    sorted_stss = sorted(set(track.stss))
    stss_set = set(sorted_stss)
    kf_positions: dict[int, tuple[int, int]] = {}
    sample_idx = 1
    num_chunks = len(track.chunk_offsets)
    sample_count = track.sample_count
    stsc = track.stsc
    for i, (first_chunk, samples_per_chunk, _sdi) in enumerate(stsc):
        if first_chunk < 1 or samples_per_chunk <= 0:
            return None
        next_first = stsc[i + 1][0] if i + 1 < len(stsc) else num_chunks + 1
        if next_first < first_chunk or next_first > num_chunks + 1:
            return None
        for chunk_1based in range(first_chunk, next_first):
            offset = track.chunk_offsets[chunk_1based - 1]
            for _ in range(samples_per_chunk):
                if sample_idx > sample_count:
                    return None
                size = track.sample_sizes[sample_idx - 1]
                if sample_idx in stss_set:
                    if size <= 0 or offset < 0 or offset + size > file_size:
                        return None
                    kf_positions[sample_idx] = (offset, size)
                offset += size
                sample_idx += 1

    if len(kf_positions) != len(sorted_stss):
        return None

    ctts_entries = _parse_signed_ctts(moov, trak_box)
    ctts_idx = 0
    ctts_sample_end = ctts_entries[0][0] + 1 if ctts_entries else 0
    ctts_offset = ctts_entries[0][1] if ctts_entries else 0

    keyframes: list[_Mp4Keyframe] = []
    stss_i = 0
    cur_sample = 1
    cur_dts = 0
    for count, delta in track.stts:
        end_sample = cur_sample + count
        while stss_i < len(sorted_stss) and sorted_stss[stss_i] < end_sample:
            s_idx = sorted_stss[stss_i]
            while ctts_entries and s_idx >= ctts_sample_end and ctts_idx + 1 < len(ctts_entries):
                ctts_idx += 1
                ctts_sample_end += ctts_entries[ctts_idx][0]
                ctts_offset = ctts_entries[ctts_idx][1]
            cto = ctts_offset if (ctts_entries and s_idx < ctts_sample_end) else 0
            dts = cur_dts + (s_idx - cur_sample) * delta
            pts_seconds = max(0.0, (dts + cto) / track_timescale + time_shift)
            byte_offset, byte_size = kf_positions[s_idx]
            keyframes.append(_Mp4Keyframe(pts_seconds, byte_offset, byte_size))
            stss_i += 1
        cur_dts += count * delta
        cur_sample = end_sample

    if not keyframes:
        return None

    duration_seconds = int(mdhd.duration() / track_timescale)
    return _Mp4KeyframeIndex(
        codec_name=codec_name,
        extradata=extradata,
        duration_seconds=duration_seconds,
        keyframes=tuple(keyframes),
    )


def _decode_raw_keyframe(av, codec_ctx: Any, payload: bytes) -> Any | None:
    try:
        frames = codec_ctx.decode(av.Packet(payload))
        if not frames:
            frames = codec_ctx.decode(None)
    except Exception:  # noqa: BLE001 - 单帧损坏由调用方决定跳过或回退
        codec_ctx.flush_buffers()
        return None
    codec_ctx.flush_buffers()
    for frame in frames:
        if not frame.is_corrupt and int(frame.width or 0) > 0 and int(frame.height or 0) > 0:
            return frame
    return None


def _generate_thumbnails_mp4(
    *,
    av,
    reader: Any,
    duration_seconds: int,
    interval_seconds: int,
    workspace: Path,
    progress_callback: Callable[[str], None] | None,
    stats_out: dict[str, Any] | None,
) -> list[tuple[int, str]] | None:
    """MP4 精确关键帧快路径（严格单连接）；无法解析、长 GOP 或首帧解码失败时回退 PyAV。"""
    file_size = _reader_file_size(reader)
    if file_size is None:
        return None
    moov = _load_mp4_moov(reader, file_size)
    if moov is None:
        return None
    try:
        index = _parse_mp4_keyframe_index(moov, file_size)
    except (IndexError, KeyError, ValueError, struct.error):
        return None
    if index is None:
        return None

    duration = duration_seconds if duration_seconds > 0 else index.duration_seconds
    if duration <= 0:
        return None
    offsets = list(range(0, duration, max(1, interval_seconds))) or [0]

    kf_times = [item.pts_seconds for item in index.keyframes]
    targets: list[tuple[int, _Mp4Keyframe]] = []
    used_offsets: set[int] = set()
    for target_t in offsets:
        pos = bisect.bisect_right(kf_times, float(target_t)) - 1
        keyframe = index.keyframes[max(0, pos)]
        frame_time = int(keyframe.pts_seconds)
        if frame_time in used_offsets:
            continue
        used_offsets.add(frame_time)
        targets.append((frame_time, keyframe))

    if len(targets) < len(offsets) and len(targets) < max(
        1, int(len(offsets) * _MP4_KEYFRAME_COVERAGE_THRESHOLD)
    ):
        return None

    codec_ctx = av.CodecContext.create(index.codec_name, "r")
    codec_ctx.extradata = index.extradata
    codec_ctx.thread_count = 1

    # 首帧先同步验证，确认裸包 + extradata 可正常解码后再跑完整流水线
    first_time, first_kf = targets[0]
    first_payload = _read_exact(reader, first_kf.byte_offset, first_kf.byte_size)
    first_frame = _decode_raw_keyframe(av, codec_ctx, first_payload)
    if first_frame is None:
        return None

    artifacts: list[tuple[int, str]] = []
    first_dest = workspace / f"thumbnail-{first_time}.webp"
    if _save_thumbnail_frame(first_frame, first_dest):
        artifacts.append((first_time, first_dest.name))
    if progress_callback is not None:
        progress_callback(f"正在生成缩略图 · 已生成 {len(artifacts)}/{len(offsets)} 张")

    if len(targets) > 1:
        # 主线程严格单连接顺序拉精确 Range，单消费线程并行解码 + swscale + WebP，避免 CPU 阻塞网络。
        work_queue: queue.Queue[tuple[int, int, bytes] | None] = queue.Queue(
            maxsize=_MP4_DECODE_QUEUE_SIZE
        )
        consumer_error: list[BaseException] = []
        last_index = len(targets) - 1

        def decode_worker() -> None:
            try:
                while True:
                    item = work_queue.get()
                    if item is None:
                        return
                    idx, frame_time, payload = item
                    frame = _decode_raw_keyframe(av, codec_ctx, payload)
                    if frame is not None:
                        destination = workspace / f"thumbnail-{frame_time}.webp"
                        if _save_thumbnail_frame(frame, destination):
                            artifacts.append((frame_time, destination.name))
                    if progress_callback is not None and (idx % 10 == 0 or idx == last_index):
                        progress_callback(
                            f"正在生成缩略图 · 已生成 {len(artifacts)}/{len(offsets)} 张"
                        )
            except BaseException as exc:  # noqa: BLE001 - 透传回主线程
                consumer_error.append(exc)

        worker = threading.Thread(
            target=decode_worker, name="cloud115-mp4-thumb-decode", daemon=True
        )
        worker.start()
        try:
            for idx, (frame_time, keyframe) in enumerate(targets[1:], start=1):
                if consumer_error or not worker.is_alive():
                    break
                payload = _read_exact(reader, keyframe.byte_offset, keyframe.byte_size)
                while worker.is_alive() and not consumer_error:
                    try:
                        work_queue.put((idx, frame_time, payload), timeout=0.1)
                        break
                    except queue.Full:
                        continue
        finally:
            while worker.is_alive():
                try:
                    work_queue.put(None, timeout=0.1)
                    break
                except queue.Full:
                    continue
            worker.join()
        if consumer_error:
            raise consumer_error[0]

    if stats_out is not None:
        stats_out["mode"] = "mp4_exact"
        stats_out["duration_seconds"] = duration
        stats_out["expected_count"] = len(offsets)
        stats_out["fetched_bytes"] = int(getattr(reader, "fetched_bytes", 0))
    return artifacts


def _frame_time_seconds(frame: Any, stream: Any, fallback_packet: Any = None) -> int:
    """换算为相对播放起点的秒级偏移（兼容非零 start_time 的 MKV/WMV/TS）。"""
    pts = getattr(frame, "pts", None)
    time_base = getattr(stream, "time_base", None) or getattr(frame, "time_base", None)
    seconds: float | None = None
    if pts is not None and time_base:
        seconds = float(pts * time_base)
    elif fallback_packet is not None and fallback_packet.pts is not None and fallback_packet.time_base:
        seconds = float(fallback_packet.pts * fallback_packet.time_base)
    elif getattr(frame, "time", None) is not None:
        seconds = float(frame.time)
    if seconds is None:
        return 0
    start_time = getattr(stream, "start_time", None)
    if start_time is not None and time_base:
        seconds -= float(start_time * time_base)
    return max(0, int(seconds))


def _duration_seconds(av, container: Any, stream: Any) -> int:
    stream_duration = getattr(stream, "duration", None)
    stream_time_base = getattr(stream, "time_base", None)
    if stream_duration and stream_time_base:
        seconds = int(stream_duration * stream_time_base)
        if seconds > 0:
            return seconds
    container_duration = getattr(container, "duration", None)
    time_base = getattr(av, "time_base", None)
    if container_duration and time_base:
        seconds = int(container_duration / time_base)
        if seconds > 0:
            return seconds
    return 0


def _grab_keyframe(av, container: Any, stream: Any, target_seconds: float, used_offsets: set[int]):
    """seek 到目标之前最近的关键帧，只解这一帧并立即 flush；返回 (帧时刻, VideoFrame)。"""
    try:
        container.seek(int(target_seconds * av.time_base), backward=True)
    except Exception as exc:
        if isinstance(exc, Cloud115Error):
            raise
        raise Cloud115RequestError("115 媒体 seek 失败") from exc

    codec_ctx = stream.codec_context
    codec_ctx.flush_buffers()
    steps = 0
    for packet in container.demux(stream):
        if packet.size == 0:
            continue
        if steps == 0 and not packet.is_keyframe:
            continue
        frames = codec_ctx.decode(packet)
        if steps == 0 and not frames:
            # 含 B 帧的视频首包不会立刻吐帧，直接 flush 即可拿到关键帧，无需多拉后续 P/B 帧
            flushed = codec_ctx.decode(None)
            codec_ctx.flush_buffers()
            candidate = next((f for f in flushed if not f.is_corrupt), None)
            if candidate is not None:
                frame_time = _frame_time_seconds(candidate, stream, packet)
                if frame_time not in used_offsets:
                    used_offsets.add(frame_time)
                    return frame_time, candidate
            # 命中同一关键帧（长 GOP）：重喂首个关键帧继续向后解直到出现新秒级偏移
            frames = codec_ctx.decode(packet)
        for frame in frames:
            steps += 1
            if steps > _MAX_FRAME_STEPS:
                return None
            if frame.is_corrupt:
                continue
            frame_time = _frame_time_seconds(frame, stream, packet)
            if frame_time in used_offsets:
                continue
            used_offsets.add(frame_time)
            return frame_time, frame
        steps = max(steps, 1)
    for frame in codec_ctx.decode(None):
        if frame.is_corrupt:
            continue
        frame_time = _frame_time_seconds(frame, stream)
        if frame_time in used_offsets:
            continue
        used_offsets.add(frame_time)
        return frame_time, frame
    return None


def generate_thumbnails(
    *,
    av,
    reader_factory: Callable[[], Any],
    duration_seconds: int,
    interval_seconds: int,
    workspace: Path,
    progress_callback: Callable[[str], None] | None = None,
    stats_out: dict[str, Any] | None = None,
) -> list[tuple[int, str]]:
    """按间隔抽关键帧写 WebP，返回 (offset_seconds, relative_path) 列表（严格单连接）。"""
    requested_duration = max(0, int(duration_seconds))
    step = max(1, int(interval_seconds))

    with reader_factory() as reader:
        mp4_artifacts = _generate_thumbnails_mp4(
            av=av,
            reader=reader,
            duration_seconds=requested_duration,
            interval_seconds=step,
            workspace=workspace,
            progress_callback=progress_callback,
            stats_out=stats_out,
        )
        if mp4_artifacts is not None:
            return mp4_artifacts

        reader.seek(0)
        # probesize 属容器级选项，必须走 container_options：PyAV 15.x 传 options 会在
        # MPEG-PS/TS 等 probe 后动态增流的容器上触发 InputContainer c_options 越界释放崩溃（PyAV #2010）。
        container = av.open(reader, container_options={"probesize": str(8 * 1024 * 1024)})
        try:
            if not container.streams.video:
                raise ValueError("video stream missing")
            stream = container.streams.video[0]
            duration = requested_duration or _duration_seconds(av, container, stream)
            if duration <= 0:
                if stats_out is not None:
                    stats_out["mode"] = "pyav"
                    stats_out["duration_seconds"] = 0
                    stats_out["expected_count"] = 0
                    stats_out["fetched_bytes"] = int(getattr(reader, "fetched_bytes", 0))
                return []
            offsets = list(range(0, duration, step)) or [0]
            artifacts: list[tuple[int, str]] = []
            used_offsets: set[int] = set()
            if progress_callback is not None:
                progress_callback(f"正在生成缩略图 · 已生成 0/{len(offsets)} 张")
            for index, offset in enumerate(offsets):
                sampled = _grab_keyframe(av, container, stream, float(offset), used_offsets)
                if sampled is None:
                    continue
                frame_time, frame = sampled
                destination = workspace / f"thumbnail-{frame_time}.webp"
                if _save_thumbnail_frame(frame, destination):
                    artifacts.append((frame_time, destination.name))
                if progress_callback is not None and (index % 10 == 0 or index == len(offsets) - 1):
                    progress_callback(f"正在生成缩略图 · 已生成 {len(artifacts)}/{len(offsets)} 张")
            if stats_out is not None:
                stats_out["mode"] = "pyav"
                stats_out["duration_seconds"] = duration
                stats_out["expected_count"] = len(offsets)
                stats_out["fetched_bytes"] = int(getattr(reader, "fetched_bytes", 0))
            return artifacts
        finally:
            container.close()
