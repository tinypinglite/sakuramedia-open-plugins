"""PyAV 相关的媒体处理：缩略图、剪辑、时长/分辨率/编码探测、封面源。

全部通过 `GuangyapanRangeReader` 远端按需读取，不把整个文件拉下来：
- 常规 MP4（H.264 / HEVC）：先一次性解析 `moov` 索引拿到全部目标关键帧的精确字节偏移与
  长度，再按精确字节区间单发拉取（1 请求/帧、零多读）并与后台解码线程流水线重叠；
- 非 MP4（MKV / WMV 等）、分片 MP4 或长 GOP 文件：回退 PyAV 容器抽帧，单次 seek 只解首个
  关键帧包并立即 flush，避免 B 帧重排拖入后续帧与音频流量。
"""

from __future__ import annotations

import bisect
import contextlib
import queue
import struct
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .exceptions import (
    GuangyapanError,
    GuangyapanReadBudgetExceeded,
    GuangyapanRequestError,
)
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
_MP4_DECODE_QUEUE_SIZE = 16
_MP4_MAX_DECODE_WORKERS = 2
_MP4_MULTI_HOST_MIN_TARGETS = 20
_MP4_MAX_HOST_FAILOVER_RETRIES = 2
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


def _require_av():
    try:
        import av  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - 宿主环境自带 av
        raise GuangyapanRequestError("宿主环境缺少 PyAV，无法处理媒体") from exc
    return av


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


def open_container(reader):
    av = _require_av()
    # probesize 属容器级选项，必须走 container_options：PyAV 15.x 传 options 会在
    # MPEG-PS/TS 等 probe 后动态增流的容器上触发 InputContainer c_options 越界释放崩溃（PyAV #2010）。
    container = av.open(reader, container_options={"probesize": str(8 * 1024 * 1024)})
    if not container.streams.video:
        container.close()
        raise GuangyapanRequestError("光鸭文件没有视频流")
    return container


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
    extra_readers_factory: Callable[[str], Sequence[Any]] | None,
    duration_seconds: int,
    interval_seconds: int,
    workspace: Path,
    progress_callback: Callable[[str], None] | None,
    stats_out: dict[str, Any] | None,
) -> list[tuple[int, str]] | None:
    """MP4 精确关键帧快路径；无法解析、长 GOP 或首帧解码失败时返回 None 回退 PyAV。"""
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

    # 长 GOP 导致大量采样点撞到同一关键帧时，回退 PyAV 向后解非关键帧保证覆盖率
    if len(targets) < len(offsets) and len(targets) < max(
        1, int(len(offsets) * _MP4_KEYFRAME_COVERAGE_THRESHOLD)
    ):
        return None

    first_codec_ctx = av.CodecContext.create(index.codec_name, "r")
    first_codec_ctx.extradata = index.extradata
    first_codec_ctx.thread_count = 1

    # 首帧先同步验证，确认裸包 + extradata 可正常解码后再跑完整流水线
    first_time, first_kf = targets[0]
    first_payload = _read_exact(reader, first_kf.byte_offset, first_kf.byte_size)
    first_frame = _decode_raw_keyframe(av, first_codec_ctx, first_payload)
    if first_frame is None:
        return None

    artifacts: list[tuple[int, str]] = []
    first_dest = workspace / f"thumbnail-{first_time}.webp"
    if _save_thumbnail_frame(first_frame, first_dest):
        artifacts.append((first_time, first_dest.name))
    if progress_callback is not None:
        progress_callback(f"正在生成缩略图 · 已生成 {len(artifacts)}/{len(offsets)} 张")

    edge_host_count = 1
    total_fetched_bytes = int(getattr(reader, "fetched_bytes", 0))
    if len(targets) > 1:
        extra_readers: list[Any] = []
        if (
            extra_readers_factory is not None
            and len(targets) >= _MP4_MULTI_HOST_MIN_TARGETS
        ):
            primary_host = str(getattr(reader, "current_host", "") or "")
            extra_readers = list(extra_readers_factory(primary_host) or ())

        with contextlib.ExitStack() as stack:
            for extra in extra_readers:
                stack.enter_context(extra)
            all_readers = [reader, *extra_readers]
            edge_host_count = len(all_readers)

            # 每个独立 CDN 边缘节点配一条顺序 fetcher（严格单连接在飞，遵守单节点 5 req/s），
            # 解码线程池并行做解码 + swscale 缩放 + WebP 编码，消除 CPU 对网络节拍的挤占。
            fetch_queue: queue.Queue[tuple[int, int, _Mp4Keyframe, int]] = queue.Queue()
            for idx, (frame_time, keyframe) in enumerate(targets[1:], start=1):
                fetch_queue.put((idx, frame_time, keyframe, 0))

            decode_queue: queue.Queue[tuple[int, bytes] | None] = queue.Queue(
                maxsize=max(_MP4_DECODE_QUEUE_SIZE, edge_host_count * 4)
            )
            abort_event = threading.Event()
            state_lock = threading.Lock()
            fatal_error: list[BaseException] = []
            active_fetchers = edge_host_count
            pending_fetches = len(targets) - 1
            completed_count = 1
            total_targets = len(targets)

            def record_fatal(exc: BaseException) -> None:
                with state_lock:
                    if not fatal_error:
                        fatal_error.append(exc)
                abort_event.set()

            def decode_worker(initial_ctx: Any | None = None) -> None:
                nonlocal completed_count
                ctx = initial_ctx
                if ctx is None:
                    ctx = av.CodecContext.create(index.codec_name, "r")
                    ctx.extradata = index.extradata
                    ctx.thread_count = 1
                try:
                    while not abort_event.is_set():
                        try:
                            item = decode_queue.get(timeout=0.1)
                        except queue.Empty:
                            continue
                        if item is None:
                            return
                        frame_time, payload = item
                        frame = _decode_raw_keyframe(av, ctx, payload)
                        saved_name: str | None = None
                        if frame is not None:
                            destination = workspace / f"thumbnail-{frame_time}.webp"
                            if _save_thumbnail_frame(frame, destination):
                                saved_name = destination.name
                        with state_lock:
                            if saved_name is not None:
                                artifacts.append((frame_time, saved_name))
                            completed_count += 1
                            done_now = completed_count
                            artifact_count = len(artifacts)
                            if progress_callback is not None and (
                                done_now % 10 == 0 or done_now == total_targets
                            ):
                                progress_callback(
                                    f"正在生成缩略图 · 已生成 {artifact_count}/{len(offsets)} 张"
                                )
                except BaseException as exc:  # noqa: BLE001 - 透传回主线程
                    record_fatal(exc)

            def fetch_worker(edge_reader: Any) -> None:
                nonlocal active_fetchers, pending_fetches
                try:
                    while not abort_event.is_set():
                        try:
                            idx, frame_time, keyframe, retries = fetch_queue.get(timeout=0.05)
                        except queue.Empty:
                            with state_lock:
                                if pending_fetches <= 0:
                                    return
                            continue
                        try:
                            payload = _read_exact(
                                edge_reader, keyframe.byte_offset, keyframe.byte_size
                            )
                        except GuangyapanReadBudgetExceeded as exc:
                            record_fatal(exc)
                            return
                        except GuangyapanError as exc:
                            with state_lock:
                                active_fetchers -= 1
                                remaining = active_fetchers
                                if remaining > 0 and retries < _MP4_MAX_HOST_FAILOVER_RETRIES:
                                    requeue = True
                                elif remaining > 0:
                                    pending_fetches -= 1
                                    requeue = False
                                else:
                                    if not fatal_error:
                                        fatal_error.append(exc)
                                    requeue = False
                            if requeue:
                                # 单节点异常但还有健康节点：把当前帧交回队列并仅退出故障节点
                                fetch_queue.put((idx, frame_time, keyframe, retries + 1))
                                return
                            if remaining <= 0:
                                abort_event.set()
                            return
                        with state_lock:
                            pending_fetches -= 1
                        while not abort_event.is_set():
                            try:
                                decode_queue.put((frame_time, payload), timeout=0.1)
                                break
                            except queue.Full:
                                continue
                except BaseException as exc:  # noqa: BLE001 - 透传回主线程
                    record_fatal(exc)

            decode_worker_count = min(_MP4_MAX_DECODE_WORKERS, edge_host_count)
            dec_threads = [
                threading.Thread(
                    target=decode_worker,
                    args=(first_codec_ctx if i == 0 else None,),
                    name=f"guangya-mp4-thumb-decode-{i}",
                    daemon=True,
                )
                for i in range(decode_worker_count)
            ]
            fetch_threads = [
                threading.Thread(
                    target=fetch_worker,
                    args=(edge_reader,),
                    name=f"guangya-mp4-thumb-fetch-{i}",
                    daemon=True,
                )
                for i, edge_reader in enumerate(all_readers)
            ]
            for thread in dec_threads:
                thread.start()
            try:
                for thread in fetch_threads:
                    thread.start()
                for thread in fetch_threads:
                    thread.join()
            finally:
                for _ in dec_threads:
                    while not abort_event.is_set() and any(t.is_alive() for t in dec_threads):
                        try:
                            decode_queue.put(None, timeout=0.1)
                            break
                        except queue.Full:
                            continue
                for thread in dec_threads:
                    thread.join()
            total_fetched_bytes = sum(
                int(getattr(edge_reader, "fetched_bytes", 0)) for edge_reader in all_readers
            )
            if fatal_error:
                raise fatal_error[0]

    artifacts.sort(key=lambda item: item[0])
    if stats_out is not None:
        stats_out["mode"] = "mp4_exact"
        stats_out["edge_hosts"] = edge_host_count
        stats_out["duration_seconds"] = duration
        stats_out["expected_count"] = len(offsets)
        stats_out["fetched_bytes"] = total_fetched_bytes
    return artifacts


def generate_thumbnails(
    *,
    reader_factory: Callable[[], Any],
    extra_readers_factory: Callable[[str], Sequence[Any]] | None = None,
    duration_seconds: int,
    interval_seconds: int,
    workspace: Path,
    progress_callback: Callable[[str], None] | None = None,
    stats_out: dict[str, Any] | None = None,
) -> list[tuple[int, str]]:
    """按间隔抽关键帧写 WebP，返回 (offset_seconds, relative_path) 列表。

    常规 H.264/HEVC MP4 优先走 `moov` 精确关键帧 Range 路径（1 请求/帧、零多读）；
    提供 `extra_readers_factory` 时按独立 CDN 边缘节点分流并发拉取。
    非 MP4、分片 MP4 或长 GOP 文件自动回退 PyAV 容器单关键帧抽帧路径。
    返回的 offset 均为这一帧的真实时刻，保证点选缩略图跳转精确。
    """
    av = _require_av()
    requested_duration = max(0, int(duration_seconds))
    step = max(1, int(interval_seconds))

    with reader_factory() as reader:
        mp4_artifacts = _generate_thumbnails_mp4(
            av=av,
            reader=reader,
            extra_readers_factory=extra_readers_factory,
            duration_seconds=requested_duration,
            interval_seconds=step,
            workspace=workspace,
            progress_callback=progress_callback,
            stats_out=stats_out,
        )
        if mp4_artifacts is not None:
            return mp4_artifacts

        # 回退 PyAV 路径：归零读取位置，复用同一 reader（保持直链与流量预算连续）
        reader.seek(0)
        container = open_container(reader)
        try:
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


def _frame_time_seconds(frame: Any, stream: Any, fallback_packet: Any = None) -> int:
    """`codec_context.decode()` 产出的帧可能未继承 `stream.time_base`，需优先用 `stream.time_base` 换算。"""
    pts = getattr(frame, "pts", None)
    time_base = getattr(stream, "time_base", None) or getattr(frame, "time_base", None)
    if pts is not None and time_base:
        return max(0, int(pts * time_base))
    if fallback_packet is not None and fallback_packet.pts is not None and fallback_packet.time_base:
        return max(0, int(fallback_packet.pts * fallback_packet.time_base))
    if getattr(frame, "time_base", None):
        return max(0, int(frame.time or 0))
    return 0


def _grab_keyframe(av, container, stream, target_seconds: float, used_offsets: set[int]):
    """seek 到目标之前最近的关键帧，只解这一帧并立即 flush；返回 (帧时刻, VideoFrame)。"""
    try:
        container.seek(int(target_seconds * av.time_base), backward=True)
    except Exception as exc:
        if isinstance(exc, GuangyapanError):
            raise
        raise GuangyapanRequestError("光鸭媒体 seek 失败") from exc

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


def create_clip(
    *,
    reader_factory: Callable[[], Any],
    start_offset_seconds: int,
    end_offset_seconds: int,
    workspace: Path,
) -> str:
    """把 [start, end) 区间 remux 成 MP4（不转码），返回相对路径。"""
    av = _require_av()
    start = max(0, int(start_offset_seconds))
    end = max(start + 1, int(end_offset_seconds))
    destination = workspace / f"clip-{start}-{end}.mp4"

    with reader_factory() as reader:
        container = open_container(reader)
        output = av.open(str(destination), mode="w", format="mp4")
        try:
            out_streams: dict[int, Any] = {}
            for stream in container.streams:
                out_streams[stream.index] = output.add_stream_from_template(stream)
            container.seek(int(start * av.time_base), backward=True)
            for packet in container.demux():
                if packet.size == 0 or packet.dts is None:
                    continue
                time_base = packet.time_base
                seconds = float(packet.dts * time_base) if time_base else 0.0
                if seconds < start:
                    continue
                if seconds >= end:
                    break
                packet.stream = out_streams[packet.stream.index]
                output.mux(packet)
        finally:
            container.close()
            output.close()

    if not destination.is_file() or destination.stat().st_size <= 0:
        raise GuangyapanRequestError("光鸭片段生成失败")
    return destination.name


def probe_video(*, reader_factory: Callable[[], Any]) -> dict[str, Any]:
    """读取时长 / 分辨率 / 编码信息（私有接口不返回这些，只能本地探）。"""
    av = _require_av()
    with reader_factory() as reader:
        container = open_container(reader)
        try:
            stream = container.streams.video[0]
            duration = _duration_seconds(av, container, stream)
            width = int(stream.codec_context.width or 0)
            height = int(stream.codec_context.height or 0)
            info: dict[str, Any] = {}
            container_info: dict[str, Any] = {}
            video_stream_info: dict[str, Any] = {}
            if width and height:
                info["resolution"] = {"width": width, "height": height}
                video_stream_info["width"] = width
                video_stream_info["height"] = height
            if duration:
                info["duration"] = duration
                container_info["duration_seconds"] = duration
            if stream.codec_context.name:
                info["videoCodec"] = stream.codec_context.name
                video_stream_info["codec"] = stream.codec_context.name
            bit_rate = getattr(stream, "bit_rate", None) or getattr(container, "bit_rate", None)
            if bit_rate:
                info["bitRate"] = int(bit_rate)
                video_stream_info["bitrate"] = int(bit_rate)
            frame_rate = getattr(stream, "average_rate", None)
            if frame_rate:
                info["frameRate"] = int(round(float(frame_rate)))
                video_stream_info["frame_rate"] = round(float(frame_rate), 3)
            if container_info:
                info["container"] = container_info
            if video_stream_info:
                info["video"] = video_stream_info
            return {
                "duration_seconds": duration,
                "resolution": f"{width}x{height}" if width and height else None,
                "video_info": info,
            }
        finally:
            container.close()


def _duration_seconds(av, container, stream) -> int:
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
