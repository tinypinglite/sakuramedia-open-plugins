"""本地媒体文件采样哈希、缩略图生成与无损片段剪辑。"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

from src.plugins.provider_protocol import (
    ClipArtifact,
    ProviderOperationError,
    ThumbnailArtifact,
    ThumbnailGeneration,
)

from .common import FileIdentity, ensure_under, reject_symlink_components
from .translations import Translator

logger = logging.getLogger(__name__)

_HASH_MIB = 1024 * 1024
_HASH_HEAD_TAIL_BYTES = 3 * _HASH_MIB
_HASH_MIDDLE_BYTES = _HASH_MIB
_HASH_FULL_THRESHOLD = 8 * _HASH_MIB
_HASH_DOMAIN = b"media-file-hash-v1"

_THUMBNAIL_INTERVAL_SECONDS = 10
_THUMBNAIL_MAX_SIZE = (640, 360)
_THUMBNAIL_WEBP_QUALITY = 82
_THUMBNAIL_WEBP_METHOD = 4


def compute_sampled_file_hash(path: Path, expected_size: int) -> str:
    """按宿主 media-file-hash-v1 协议计算文件哈希，并在首尾校验文件未被修改。"""
    with path.open("rb") as handle:
        initial = FileIdentity.from_stat(os.fstat(handle.fileno()))
        if initial.size != expected_size:
            raise ValueError("media size mismatch")

        def read_at(offset: int, length: int) -> bytes:
            handle.seek(offset)
            data = handle.read(length)
            if len(data) != length:
                raise ValueError("short read")
            return data

        if expected_size < _HASH_FULL_THRESHOLD:
            full_sha1 = hashlib.sha1(read_at(0, expected_size)).digest()
            payload = (
                _HASH_DOMAIN
                + b"\x00full\x00"
                + expected_size.to_bytes(8, "big", signed=False)
                + full_sha1
            )
        else:
            head_sha1 = hashlib.sha1(read_at(0, _HASH_HEAD_TAIL_BYTES)).digest()
            tail_sha1 = hashlib.sha1(
                read_at(expected_size - _HASH_HEAD_TAIL_BYTES, _HASH_HEAD_TAIL_BYTES)
            ).digest()
            slot_count = (expected_size - 2 * _HASH_HEAD_TAIL_BYTES) // _HASH_MIDDLE_BYTES
            slot_1 = int.from_bytes(head_sha1[:8], "big") % slot_count
            candidate = int.from_bytes(tail_sha1[:8], "big") % (slot_count - 1)
            slot_2 = candidate if candidate < slot_1 else candidate + 1
            middle_1_sha1 = hashlib.sha1(
                read_at(_HASH_HEAD_TAIL_BYTES + slot_1 * _HASH_MIDDLE_BYTES, _HASH_MIDDLE_BYTES)
            ).digest()
            middle_2_sha1 = hashlib.sha1(
                read_at(_HASH_HEAD_TAIL_BYTES + slot_2 * _HASH_MIDDLE_BYTES, _HASH_MIDDLE_BYTES)
            ).digest()
            payload = (
                _HASH_DOMAIN
                + b"\x00sampled\x00"
                + expected_size.to_bytes(8, "big", signed=False)
                + head_sha1
                + tail_sha1
                + middle_1_sha1
                + middle_2_sha1
            )

        if FileIdentity.from_stat(os.fstat(handle.fileno())) != initial:
            raise ValueError("media changed during hashing")

    return f"media-file-hash-v1:{hashlib.sha1(payload).hexdigest()}"


def _stream_start_seconds(stream: Any) -> float:
    start_time = getattr(stream, "start_time", None)
    time_base = getattr(stream, "time_base", None)
    if start_time is not None and time_base is not None:
        return float(start_time * time_base)
    return 0.0


def _frame_offset_seconds(frame: Any, video: Any, fallback: int) -> int:
    """将帧的绝对时间戳转换为相对播放起点的秒数。"""
    frame_time = getattr(frame, "time", None)
    time_base = getattr(video, "time_base", None)
    if frame_time is None:
        pts = getattr(frame, "pts", None)
        if pts is not None and time_base is not None:
            frame_time = float(pts * time_base)
    if frame_time is None:
        return max(0, int(fallback))
    frame_time -= _stream_start_seconds(video)
    return max(0, int(frame_time))


def _resolve_duration_seconds(container: Any, stream: Any, av_module: Any, hint: int) -> int:
    duration = max(0, hint)
    if duration > 0:
        return duration
    stream_duration = getattr(stream, "duration", None)
    stream_time_base = getattr(stream, "time_base", None)
    if stream_duration is not None and stream_time_base:
        duration = max(0, int(float(stream_duration * stream_time_base)))
    if duration <= 0:
        container_duration = getattr(container, "duration", None)
        av_time_base = getattr(av_module, "time_base", None)
        if container_duration is not None and av_time_base:
            duration = max(0, int(float(container_duration / av_time_base)))
    return duration


def generate_video_thumbnails(
    *,
    source: Path,
    workspace: Path,
    media_id: int,
    duration_hint: int,
    translations: Translator,
    error_factory: Callable[..., ProviderOperationError],
    progress_callback: Callable[[str], None] | None = None,
) -> ThumbnailGeneration:
    """按固定间隔定位视频关键帧并输出 WebP 缩略图。"""
    try:
        import av
        from PIL import Image
    except ImportError as exc:
        raise error_factory(
            "generate_thumbnails",
            "unavailable",
            "storage.error.thumbnail_component_unavailable",
            retryable=True,
        ) from exc

    artifacts: list[ThumbnailArtifact] = []
    failed_count = 0
    seen_offsets: set[int] = set()

    def write_thumbnail(frame: Any, actual_offset: int) -> None:
        relative = f"thumbnail-{actual_offset}.webp"
        destination = workspace / relative
        reject_symlink_components(destination)
        temporary = workspace / f".thumbnail-{secrets.token_hex(8)}.tmp"
        image = None
        try:
            image = frame.to_image()
            image.thumbnail(_THUMBNAIL_MAX_SIZE, Image.Resampling.LANCZOS)
            image.save(
                temporary,
                format="WEBP",
                quality=_THUMBNAIL_WEBP_QUALITY,
                method=_THUMBNAIL_WEBP_METHOD,
            )
            if not temporary.is_file() or temporary.stat().st_size == 0:
                raise ValueError("empty thumbnail")
            os.replace(temporary, destination)
            artifacts.append(ThumbnailArtifact(offset_seconds=actual_offset, relative_path=relative))
        except ProviderOperationError:
            raise
        except Exception as exc:
            raise error_factory(
                "generate_thumbnails",
                "unavailable",
                "storage.error.thumbnail_failed",
                retryable=True,
            ) from exc
        finally:
            if image is not None:
                image.close()
            temporary.unlink(missing_ok=True)

    try:
        with av.open(str(source)) as container:
            video_streams = getattr(container.streams, "video", ())
            if not video_streams:
                raise error_factory(
                    "generate_thumbnails",
                    "unavailable",
                    "storage.error.video_stream_missing",
                    retryable=True,
                )
            stream = video_streams[0]
            duration_seconds = _resolve_duration_seconds(container, stream, av, duration_hint)
            if duration_seconds <= 0:
                return ThumbnailGeneration(expected_count=0, artifacts=())

            planned_count = duration_seconds // _THUMBNAIL_INTERVAL_SECONDS + 1
            if progress_callback:
                progress_callback(
                    translations.t("storage.progress.thumbnails", done=0, total=planned_count)
                )

            raw_start_time = getattr(stream, "start_time", None)
            start_pts = int(raw_start_time) if raw_start_time is not None else 0

            for offset in range(0, duration_seconds + 1, _THUMBNAIL_INTERVAL_SECONDS):
                try:
                    if offset == 0:
                        frame = next(container.decode(stream))
                    else:
                        time_base = float(stream.time_base or 0)
                        if time_base <= 0:
                            raise ValueError("video stream time base is missing")
                        # 加上流的 start_time，避免 .ts/.m2ts 等非零起点视频全部 seek 回开头。
                        timestamp = start_pts + int(offset / time_base)
                        container.seek(timestamp, stream=stream, backward=True, any_frame=False)
                        frame = next(container.decode(stream))
                    actual_offset = _frame_offset_seconds(frame, stream, offset)
                    if actual_offset not in seen_offsets:
                        write_thumbnail(frame, actual_offset)
                        seen_offsets.add(actual_offset)
                except ProviderOperationError:
                    # 磁盘满/工作目录写盘失败等致命错误应立即中止，不再继续空跑剩余帧。
                    raise
                except StopIteration:
                    failed_count += 1
                    logger.warning(
                        "Local thumbnail frame missing media_id=%s offset_seconds=%s",
                        media_id,
                        offset,
                    )
                except Exception as exc:  # noqa: BLE001 - 单帧解码异常允许跳过继续
                    failed_count += 1
                    logger.warning(
                        "Local thumbnail frame failed media_id=%s offset_seconds=%s detail=%s",
                        media_id,
                        offset,
                        exc,
                    )
                if progress_callback:
                    progress_callback(
                        translations.t(
                            "storage.progress.thumbnails",
                            done=len(artifacts),
                            total=planned_count,
                        )
                    )
    except ProviderOperationError:
        raise
    except Exception as exc:
        logger.warning("Local thumbnail decode failed media_id=%s detail=%s", media_id, exc)
        raise error_factory(
            "generate_thumbnails",
            "unavailable",
            "storage.error.video_decode_failed",
            retryable=True,
        ) from exc

    if not artifacts:
        raise error_factory(
            "generate_thumbnails", "source_not_found", "storage.error.no_video_frames"
        )
    expected_count = max(1, len(artifacts) + failed_count)
    return ThumbnailGeneration(expected_count=expected_count, artifacts=tuple(artifacts))


def remux_video_clip(
    *,
    source: Path,
    workspace: Path,
    media_id: int,
    start_offset_seconds: int,
    end_offset_seconds: int,
    error_factory: Callable[..., ProviderOperationError],
) -> ClipArtifact:
    """使用 PyAV 无损截取指定相对时间区间并封装为 faststart MP4。"""
    try:
        import av
    except ImportError as exc:
        raise error_factory(
            "create_clip",
            "unavailable",
            "storage.error.clip_component_unavailable",
            retryable=True,
        ) from exc

    destination = workspace / "clip.mp4"
    temporary = workspace / f".clip-{secrets.token_hex(8)}.tmp.mp4"
    input_container = None
    try:
        reject_symlink_components(destination)
        ensure_under(destination.resolve(strict=False), workspace)
        input_container = av.open(str(source), mode="r")
        video = input_container.streams.best("video")
        if video is None:
            raise ValueError("video stream missing")
        audio = input_container.streams.best("audio")
        selected = [video] if audio is None else [video, audio]

        base_seconds = _stream_start_seconds(video)
        abs_start_seconds = base_seconds + start_offset_seconds
        abs_end_seconds = base_seconds + end_offset_seconds

        input_container.seek(
            max(0, int(abs_start_seconds * av.time_base)),
            backward=True,
            any_frame=False,
        )
        # 优先对齐到实际命中的首个视频关键帧，若容器未标记 keyframe 则回退到首个有效视频包。
        origin_seconds: float | None = None
        first_video_dts: float | None = None
        for packet in input_container.demux(video):
            if packet.dts is None or packet.time_base is None:
                continue
            packet_seconds = float(packet.dts * packet.time_base)
            if first_video_dts is None:
                first_video_dts = packet_seconds
            if packet.is_keyframe:
                origin_seconds = packet_seconds
                break
            if packet_seconds >= abs_end_seconds:
                break
        if origin_seconds is None:
            origin_seconds = first_video_dts
        if origin_seconds is None:
            raise ValueError("clip seek failed")

        input_container.seek(
            max(0, int(origin_seconds * av.time_base)),
            backward=True,
            any_frame=False,
        )
        with av.open(
            str(temporary),
            mode="w",
            format="mp4",
            options={"movflags": "+faststart"},
        ) as output:
            stream_map = {
                stream: output.add_stream_from_template(stream) for stream in selected
            }
            ended_streams: set[Any] = set()
            packet_count = 0
            for packet in input_container.demux(*selected):
                if packet.dts is None or packet.time_base is None:
                    continue
                if packet.stream in ended_streams:
                    continue
                seconds = float(packet.dts * packet.time_base)
                if seconds + 1e-9 < origin_seconds:
                    continue
                if seconds >= abs_end_seconds:
                    ended_streams.add(packet.stream)
                    if len(ended_streams) == len(selected):
                        break
                    continue
                shift = round(origin_seconds / float(packet.time_base))
                if packet.pts is not None:
                    packet.pts -= shift
                packet.dts -= shift
                packet.stream = stream_map[packet.stream]
                output.mux(packet)
                packet_count += 1
            if not packet_count:
                raise ValueError("clip packet range empty")
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise ValueError("empty clip")
        os.replace(temporary, destination)
    except ProviderOperationError:
        raise
    except Exception as exc:
        logger.warning(
            "Local clip remux failed media_id=%s range=%s..%s detail=%s",
            media_id,
            start_offset_seconds,
            end_offset_seconds,
            exc,
        )
        raise error_factory(
            "create_clip",
            "unavailable",
            "storage.error.clip_failed",
            retryable=True,
        ) from exc
    finally:
        if input_container is not None:
            input_container.close()
        temporary.unlink(missing_ok=True)
    return ClipArtifact(relative_path="clip.mp4")
