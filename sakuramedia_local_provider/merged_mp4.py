"""本地存储插件的 MP4 虚拟合并（零落盘、可 Range seek）核心逻辑。

把 N 个同规格、同编码的本地 mp4（同属一部影片的多分段文件）在不落盘的前提下，
合并成一个逻辑上的单个 mp4：

- 逻辑文件 = ``ftyp + 合并 moov + mdat_box``，mdat_box 的 payload 是各 part 的 mdat
  payload 按序连续拼接；源文件全程不动。
- 合并 moov 由每个 part 的 moov 合并而来：样本表（stts/stsz/stsc/stco/co64/ctts/stss/
  sgpd/sbgp）按序拼接，chunk 偏移重写到逻辑文件坐标，mvhd/tkhd/mdhd 时长换算到各自
  timescale（32 位溢出时自动升级到 version 1）。
- 仅支持规整输入：每个 part 恰好 1 个视频轨 + 0/1 个音频轨，各 part 的编码规格与
  timescale 完全一致。不满足时抛出 ``Mp4MergeError``。
"""

from __future__ import annotations

import os
import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

_BOX_HEADER = struct.Struct(">I4s")
_LARGE_SIZE_HEADER = struct.Struct(">Q")
_UINT32_MAX = 0xFFFF_FFFF

_MERGE_ERRORS: dict[str, tuple[str, str]] = {
    "need_at_least_two": ("合并播放至少需要 2 个分段", "merged_mp4_need_at_least_two"),
    "missing_boxes": ("文件缺少 ftyp/moov/mdat 结构，无法合并播放", "merged_mp4_unsupported"),
    "fragmented": ("暂不支持分片 MP4，无法合并播放", "merged_mp4_unsupported"),
    "multiple_mdat": ("仅支持单个 mdat 的 MP4，无法合并播放", "merged_mp4_unsupported"),
    "invalid_structure": ("MP4 结构损坏或不完整，无法合并播放", "merged_mp4_unsupported"),
    "video_track_count": ("分段必须恰好包含 1 个视频轨", "merged_mp4_unsupported"),
    "audio_track_count": ("分段最多包含 1 个音频轨", "merged_mp4_unsupported"),
    "video_spec_mismatch": (
        "分段视频规格不一致（编码/分辨率/帧率不同），不支持合并播放",
        "merged_mp4_mismatched_spec",
    ),
    "audio_spec_mismatch": ("分段音频规格不一致，不支持合并播放", "merged_mp4_mismatched_spec"),
    "missing_audio": ("部分分段缺少音频轨，不支持合并播放", "merged_mp4_mismatched_spec"),
    "missing_mvhd": ("moov 缺少 mvhd", "merged_mp4_unsupported"),
    "offset_overflow": ("合并后 chunk 偏移超出 32 位范围，无法写入 stco", "merged_mp4_unsupported"),
}


class Mp4MergeError(Exception):
    """合并不支持/合并失败。message 面向用户，i18n_key 供插件本地化错误文案。"""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "merged_mp4_unsupported",
        i18n_key: str | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.i18n_key = i18n_key


def _merge_error(name: str) -> Mp4MergeError:
    message, error_code = _MERGE_ERRORS[name]
    return Mp4MergeError(
        message, error_code=error_code, i18n_key=f"storage.error.merged_mp4.{name}"
    )


# ---------------------------------------------------------------------------
# box 遍历（文件随机读与内存切片共用）
# ---------------------------------------------------------------------------


class FileReader:
    """基于 os.pread 的随机读 reader，只按需读取 ftyp/moov，不加载大文件。"""

    def __init__(self, path: str) -> None:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            self.size = os.fstat(fd).st_size
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def read(self, pos: int, n: int) -> bytes:
        return b"" if n <= 0 else os.pread(self._fd, n, pos)

    def close(self) -> None:
        os.close(self._fd)


@dataclass(frozen=True)
class BoxRef:
    type: str
    header_len: int  # 8 或 16
    payload_start: int
    end: int

    @property
    def total_len(self) -> int:
        return self.end - (self.payload_start - self.header_len)


def _walk_boxes(
    read_slice: Callable[[int, int], bytes], start: int, end: int
) -> Iterator[BoxRef]:
    pos = start
    while pos + 8 <= end:
        header = read_slice(pos, 8)
        if len(header) < 8:
            break
        size, btype = _BOX_HEADER.unpack(header)
        header_len = 8
        if size == 1:
            if pos + 16 > end:
                break
            large = read_slice(pos + 8, 8)
            if len(large) < 8:
                break
            (size,) = _LARGE_SIZE_HEADER.unpack(large)
            header_len = 16
        elif size == 0:
            size = end - pos
        payload_start = pos + header_len
        box_end = pos + size
        if box_end < payload_start or box_end > end:
            break
        yield BoxRef(btype.decode("latin1"), header_len, payload_start, box_end)
        pos = box_end


def iter_boxes(reader: FileReader, start: int = 0, end: int | None = None) -> Iterator[BoxRef]:
    return _walk_boxes(reader.read, start, reader.size if end is None else end)


def _parse_boxes_bytes(data: bytes, start: int = 0, end: int | None = None) -> list[BoxRef]:
    return list(_walk_boxes(lambda pos, n: data[pos : pos + n], start, len(data) if end is None else end))


def _box_bytes(data: bytes, ref: BoxRef) -> bytes:
    return data[ref.payload_start - ref.header_len : ref.end]


# ---------------------------------------------------------------------------
# moov / track 解析
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SbgpBox:
    version: int
    flags: int
    grouping_type: bytes
    grouping_type_parameter: bytes
    entries: tuple[tuple[int, int], ...]

    @property
    def group_key(self) -> tuple[int, int, bytes, bytes]:
        return (self.version, self.flags, self.grouping_type, self.grouping_type_parameter)


@dataclass
class TrackInfo:
    kind: str = ""
    tkhd: bytes = b""
    mdhd: bytes = b""
    hdlr: bytes = b""
    stsd: bytes = b""
    stts: list[tuple[int, int]] = field(default_factory=list)
    stsc: list[tuple[int, int, int]] = field(default_factory=list)
    sample_sizes: list[int] = field(default_factory=list)
    fixed_size: int = 0
    sample_count: int = 0
    chunk_offsets: list[int] = field(default_factory=list)
    co64: bool = False
    ctts: list[tuple[int, int]] = field(default_factory=list)
    ctts_version: int = 0
    stss: list[int] = field(default_factory=list)
    sgpds: list[bytes] = field(default_factory=list)
    sbgps: list[SbgpBox] = field(default_factory=list)
    minf_extras: list[bytes] = field(default_factory=list)
    stbl_extras: list[bytes] = field(default_factory=list)
    mdat_payload_start: int = 0

    @property
    def chunk_count(self) -> int:
        return len(self.chunk_offsets)


def _unpack_rows(payload: bytes, offset: int, count: int, fmt: str) -> list[tuple[int, ...]]:
    end = offset + count * struct.calcsize(fmt)
    if end > len(payload):
        raise _merge_error("invalid_structure")
    return list(struct.iter_unpack(fmt, payload[offset:end]))


def _unpack_fullbox_table(payload: bytes, fmt: str) -> list[tuple[int, ...]]:
    if len(payload) < 8:
        raise _merge_error("invalid_structure")
    (count,) = struct.unpack(">I", payload[4:8])
    return _unpack_rows(payload, 8, count, fmt)


def _parse_sbgp(payload: bytes) -> SbgpBox:
    if len(payload) < 12:
        raise _merge_error("invalid_structure")
    version = payload[0]
    flags = int.from_bytes(payload[1:4], "big")
    grouping_type = payload[4:8]
    if version == 1:
        if len(payload) < 16:
            raise _merge_error("invalid_structure")
        param = payload[8:12]
        (count,) = struct.unpack(">I", payload[12:16])
        offset = 16
    elif version == 0:
        param = b""
        (count,) = struct.unpack(">I", payload[8:12])
        offset = 12
    else:
        raise _merge_error("invalid_structure")
    rows = _unpack_rows(payload, offset, count, ">II")
    return SbgpBox(version, flags, grouping_type, param, tuple((int(a), int(b)) for a, b in rows))


def _parse_track(moov: bytes, ref: BoxRef) -> TrackInfo | None:
    """解析 trak box。不保留 edts/elst，避免把首段时长裁剪规则误带入合并流。"""
    kids = {b.type: b for b in _parse_boxes_bytes(moov, ref.payload_start, ref.end)}
    tkhd, mdia = kids.get("tkhd"), kids.get("mdia")
    if tkhd is None or mdia is None:
        return None

    mdia_kids = {b.type: b for b in _parse_boxes_bytes(moov, mdia.payload_start, mdia.end)}
    mdhd, hdlr, minf = mdia_kids.get("mdhd"), mdia_kids.get("hdlr"), mdia_kids.get("minf")
    if mdhd is None or hdlr is None or minf is None:
        return None

    hdlr_bytes = _box_bytes(moov, hdlr)
    if len(hdlr_bytes) < 20:
        raise _merge_error("invalid_structure")
    handler = hdlr_bytes[16:20].decode("latin1")
    kind = "video" if handler == "vide" else ("audio" if handler == "soun" else "")

    minf_boxes = _parse_boxes_bytes(moov, minf.payload_start, minf.end)
    stbl = next((b for b in minf_boxes if b.type == "stbl"), None)
    if stbl is None:
        return None

    ti = TrackInfo(
        kind=kind,
        tkhd=_box_bytes(moov, tkhd),
        mdhd=_box_bytes(moov, mdhd),
        hdlr=hdlr_bytes,
        minf_extras=[_box_bytes(moov, b) for b in minf_boxes if b.type != "stbl"],
    )

    for b in _parse_boxes_bytes(moov, stbl.payload_start, stbl.end):
        payload = moov[b.payload_start : b.end]
        btype = b.type
        if btype == "stsd":
            ti.stsd = _box_bytes(moov, b)
        elif btype == "stts":
            ti.stts = [(int(a), int(c)) for a, c in _unpack_fullbox_table(payload, ">II")]
        elif btype == "stsc":
            ti.stsc = [
                (int(fc), int(spc), int(sdi)) for fc, spc, sdi in _unpack_fullbox_table(payload, ">III")
            ]
        elif btype == "stsz":
            if len(payload) < 12:
                raise _merge_error("invalid_structure")
            fixed, count = struct.unpack(">II", payload[4:12])
            ti.fixed_size, ti.sample_count = fixed, count
            ti.sample_sizes = (
                [int(r[0]) for r in _unpack_rows(payload, 12, count, ">I")]
                if fixed == 0
                else [fixed] * count
            )
        elif btype == "stco":
            ti.chunk_offsets = [int(r[0]) for r in _unpack_fullbox_table(payload, ">I")]
        elif btype == "co64":
            ti.chunk_offsets = [int(r[0]) for r in _unpack_fullbox_table(payload, ">Q")]
            ti.co64 = True
        elif btype == "ctts":
            if len(payload) < 8 or payload[0] not in (0, 1):
                raise _merge_error("invalid_structure")
            ti.ctts_version = payload[0]
            fmt = ">Ii" if ti.ctts_version == 1 else ">II"
            ti.ctts = [(int(a), int(c)) for a, c in _unpack_fullbox_table(payload, fmt)]
        elif btype == "stss":
            ti.stss = [int(r[0]) for r in _unpack_fullbox_table(payload, ">I")]
        elif btype == "sgpd":
            ti.sgpds.append(_box_bytes(moov, b))
        elif btype == "sbgp":
            ti.sbgps.append(_parse_sbgp(payload))
        else:
            ti.stbl_extras.append(_box_bytes(moov, b))
    return ti


# ---------------------------------------------------------------------------
# moov 序列化与时间头改写（mvhd/mdhd/tkhd 32 位溢出时自动升级到 version 1）
# ---------------------------------------------------------------------------


def _box(btype: str, payload: bytes) -> bytes:
    return _BOX_HEADER.pack(8 + len(payload), btype.encode("latin1")) + payload


def _check_header_version(raw: bytes, min_v0: int, min_v1: int) -> int:
    if len(raw) < min_v0:
        raise _merge_error("invalid_structure")
    version = raw[8]
    if version == 0:
        return 0
    if version == 1 and len(raw) >= min_v1:
        return 1
    raise _merge_error("invalid_structure")


def _header_timescale(raw: bytes) -> int:
    version = _check_header_version(raw, 28, 40)
    offset = 28 if version == 1 else 20
    return struct.unpack(">I", raw[offset : offset + 4])[0]


def _mdhd_duration(raw: bytes) -> int:
    version = _check_header_version(raw, 28, 40)
    return struct.unpack(">Q", raw[32:40])[0] if version == 1 else struct.unpack(">I", raw[24:28])[0]


def _set_mvhd_or_mdhd_duration(btype: str, raw: bytes, value: int) -> bytes:
    version = _check_header_version(raw, 28, 40)
    if version == 1:
        buf = bytearray(raw)
        struct.pack_into(">Q", buf, 32, value)
        return bytes(buf)
    if value <= _UINT32_MAX:
        buf = bytearray(raw)
        struct.pack_into(">I", buf, 24, value)
        return bytes(buf)
    creation, modification, timescale = struct.unpack(">III", raw[12:24])
    payload = (
        bytes([1])
        + raw[9:12]
        + struct.pack(">QQIQ", creation, modification, timescale, value)
        + raw[28:]
    )
    return _box(btype, payload)


def _set_tkhd_duration(raw: bytes, value: int) -> bytes:
    version = _check_header_version(raw, 32, 44)
    if version == 1:
        buf = bytearray(raw)
        struct.pack_into(">Q", buf, 36, value)
        return bytes(buf)
    if value <= _UINT32_MAX:
        buf = bytearray(raw)
        struct.pack_into(">I", buf, 28, value)
        return bytes(buf)
    creation, modification, track_id, reserved = struct.unpack(">IIII", raw[12:28])
    payload = (
        bytes([1])
        + raw[9:12]
        + struct.pack(">QQIIQ", creation, modification, track_id, reserved, value)
        + raw[32:]
    )
    return _box("tkhd", payload)


def _pack_table(fmt: str, header: bytes, rows: list[tuple[int, ...]]) -> bytes:
    row_size = struct.calcsize(fmt)
    buffer = bytearray(len(header) + row_size * len(rows))
    buffer[: len(header)] = header
    offset = len(header)
    for row in rows:
        struct.pack_into(fmt, buffer, offset, *row)
        offset += row_size
    return bytes(buffer)


def _build_stsz(sizes: list[int], fixed: int, count: int) -> bytes:
    header = struct.pack(">III", 0, fixed, count)
    if fixed == 0:
        return _box("stsz", _pack_table(">I", header, [(s,) for s in sizes]))
    return _box("stsz", header)


def _build_stco(offsets: list[int], co64: bool) -> bytes:
    header = struct.pack(">II", 0, len(offsets))
    if co64:
        return _box("co64", _pack_table(">Q", header, [(o,) for o in offsets]))
    if offsets and max(offsets) > _UINT32_MAX:
        raise _merge_error("offset_overflow")
    return _box("stco", _pack_table(">I", header, [(o,) for o in offsets]))


def _build_sbgp(box: SbgpBox) -> bytes:
    ver_flags = (box.version << 24) | (box.flags & 0x00FF_FFFF)
    if box.version == 1:
        header = struct.pack(
            ">I4s4sI", ver_flags, box.grouping_type, box.grouping_type_parameter, len(box.entries)
        )
    else:
        header = struct.pack(">I4sI", ver_flags, box.grouping_type, len(box.entries))
    return _box("sbgp", _pack_table(">II", header, list(box.entries)))


def _serialize_track(t: TrackInfo) -> bytes:
    stbl_parts = [
        t.stsd,
        _box("stts", _pack_table(">II", struct.pack(">II", 0, len(t.stts)), t.stts)),
        _box("stsc", _pack_table(">III", struct.pack(">II", 0, len(t.stsc)), t.stsc)),
        _build_stsz(t.sample_sizes, t.fixed_size, t.sample_count),
        _build_stco(t.chunk_offsets, t.co64),
    ]
    if t.ctts:
        fmt = ">Ii" if t.ctts_version == 1 else ">II"
        header = struct.pack(">II", t.ctts_version << 24, len(t.ctts))
        stbl_parts.append(_box("ctts", _pack_table(fmt, header, t.ctts)))
    if t.stss:
        header = struct.pack(">II", 0, len(t.stss))
        stbl_parts.append(_box("stss", _pack_table(">I", header, [(s,) for s in t.stss])))
    stbl_parts.extend(t.sgpds)
    stbl_parts.extend(_build_sbgp(box) for box in t.sbgps)
    stbl_parts.extend(t.stbl_extras)
    stbl = _box("stbl", b"".join(stbl_parts))
    minf = _box("minf", b"".join(t.minf_extras) + stbl)
    mdia = _box("mdia", t.mdhd + t.hdlr + minf)
    return _box("trak", t.tkhd + mdia)


def _merge_sbgps(tr_parts: list[tuple[int, TrackInfo]]) -> tuple[list[bytes], list[SbgpBox]]:
    """仅当各分段 sgpd 定义一致时合并对应 sbgp，并补齐未覆盖尾样本的 group=0。"""
    first_sgpds = tr_parts[0][1].sgpds
    if not first_sgpds or not all(t.sgpds == first_sgpds for _pi, t in tr_parts):
        return [], []

    group_keys = list(dict.fromkeys(box.group_key for _pi, t in tr_parts for box in t.sbgps))
    merged_boxes: list[SbgpBox] = []
    for version, flags, grouping_type, param in group_keys:
        key = (version, flags, grouping_type, param)
        entries: list[tuple[int, int]] = []
        for _pi, t in tr_parts:
            matched = next((box for box in t.sbgps if box.group_key == key), None)
            covered = 0
            if matched is not None:
                entries.extend(matched.entries)
                covered = sum(cnt for cnt, _idx in matched.entries)
            if covered < t.sample_count:
                entries.append((t.sample_count - covered, 0))
        if entries:
            merged_boxes.append(SbgpBox(version, flags, grouping_type, param, tuple(entries)))
    return list(first_sgpds), merged_boxes


def _merge_track(
    tr_parts: list[tuple[int, TrackInfo]], mdat_starts: list[int], force_co64: bool = False
) -> TrackInfo:
    first = tr_parts[0][1]
    all_same_fixed = first.fixed_size > 0 and all(
        t.fixed_size == first.fixed_size for _pi, t in tr_parts
    )
    merged = TrackInfo(
        kind=first.kind,
        tkhd=first.tkhd,
        mdhd=first.mdhd,
        hdlr=first.hdlr,
        stsd=first.stsd,
        minf_extras=list(first.minf_extras),
        fixed_size=first.fixed_size if all_same_fixed else 0,
    )

    any_ctts = any(t.ctts for _pi, t in tr_parts)
    merged.ctts_version = (
        1
        if any(t.ctts_version == 1 or any(off < 0 for _, off in t.ctts) for _pi, t in tr_parts)
        else 0
    )

    for _pi, t in tr_parts:
        merged.stts.extend(t.stts)
        merged.sample_sizes.extend(t.sample_sizes)
        merged.sample_count += t.sample_count
        if any_ctts:
            if t.ctts:
                merged.ctts.extend(t.ctts)
            elif t.sample_count > 0:
                merged.ctts.append((t.sample_count, 0))

    if any(t.stss for _pi, t in tr_parts):
        sample_acc = 0
        for _pi, t in tr_parts:
            if t.stss:
                merged.stss.extend(s + sample_acc for s in t.stss)
            else:
                merged.stss.extend(range(sample_acc + 1, sample_acc + t.sample_count + 1))
            sample_acc += t.sample_count

    chunk_acc = 0
    for _pi, t in tr_parts:
        merged.stsc.extend((fc + chunk_acc, spc, sdi) for fc, spc, sdi in t.stsc)
        chunk_acc += t.chunk_count

    for pi, t in tr_parts:
        delta = mdat_starts[pi] - t.mdat_payload_start
        merged.chunk_offsets.extend(o + delta for o in t.chunk_offsets)

    merged.sgpds, merged.sbgps = _merge_sbgps(tr_parts)
    merged.co64 = force_co64 or any(t.co64 for _pi, t in tr_parts)
    return merged


def _sum_duration(tr_parts: list[tuple[int, TrackInfo]]) -> tuple[int, int]:
    return _header_timescale(tr_parts[0][1].mdhd), sum(_mdhd_duration(t.mdhd) for _pi, t in tr_parts)


# ---------------------------------------------------------------------------
# 顶层构建与规格校验
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MdatPart:
    path: str
    payload_start: int
    payload_len: int


@dataclass(frozen=True)
class ParsedPart:
    path: str
    ftyp: bytes
    moov: bytes
    tracks: list[TrackInfo]
    mdat_payload_len: int = 0
    mdat_payload_start: int = 0


def _mdat_box_header(payload_len: int) -> bytes:
    if 8 + payload_len > _UINT32_MAX:
        return struct.pack(">I4sQ", 1, b"mdat", 16 + payload_len)
    return struct.pack(">I4s", 8 + payload_len, b"mdat")


@dataclass(frozen=True)
class MergedLayout:
    """合并后的逻辑 mp4 布局。header 与各 part 均为只读引用，不复制 mdat 数据。"""

    header: bytes
    parts: list[MdatPart]
    _mdat_payload_start: int = 0
    _mdat_header: bytes = b""

    def __post_init__(self) -> None:
        mdat_header = _mdat_box_header(sum(p.payload_len for p in self.parts))
        object.__setattr__(self, "_mdat_header", mdat_header)
        object.__setattr__(self, "_mdat_payload_start", len(self.header) + len(mdat_header))

    @property
    def total_size(self) -> int:
        return len(self.header) + len(self._mdat_header) + sum(p.payload_len for p in self.parts)

    @property
    def mdat_payload_start(self) -> int:
        return self._mdat_payload_start

    def resolve_range(self, start: int, end: int) -> list[tuple[str, object, int, int]]:
        segments: list[tuple[str, object, int, int]] = []
        header_len = len(self.header)
        mdat_head_end = header_len + len(self._mdat_header)
        pos = start
        if pos < mdat_head_end:
            seg_end = min(end, mdat_head_end)
            if pos < header_len:
                seg_end_h = min(seg_end, header_len)
                segments.append(("mem", self.header[pos:seg_end_h], 0, 0))
                pos = seg_end_h
            if pos < mdat_head_end:
                seg_end_m = min(seg_end, mdat_head_end)
                segments.append(
                    ("mem", self._mdat_header[pos - header_len : seg_end_m - header_len], 0, 0)
                )
                pos = seg_end_m
        if pos >= end:
            return segments

        cursor = self.mdat_payload_start
        for part in self.parts:
            part_end = cursor + part.payload_len
            if pos < part_end:
                seg_start, seg_end = max(pos, cursor), min(end, part_end)
                if seg_start < seg_end:
                    segments.append(
                        ("file", part.path, part.payload_start + seg_start - cursor, seg_end - seg_start)
                    )
                pos = seg_end
            cursor = part_end
            if pos >= end:
                break
        return segments


def parse_file(path: str) -> ParsedPart:
    """只读 ftyp/moov 并定位 mdat payload 区间，不读取 mdat 数据。"""
    reader = FileReader(path)
    try:
        ftyp: bytes | None = None
        moov: bytes | None = None
        mdat_positions: list[tuple[int, int]] = []
        has_fragment_boxes = False
        for box in iter_boxes(reader):
            if box.type == "ftyp":
                ftyp = reader.read(box.payload_start, box.end - box.payload_start)
            elif box.type == "moov":
                moov = reader.read(box.payload_start, box.end - box.payload_start)
            elif box.type == "mdat":
                mdat_positions.append((box.payload_start, box.end - box.payload_start))
            elif box.type == "moof":
                has_fragment_boxes = True
        if ftyp is None or moov is None or not mdat_positions:
            raise _merge_error("missing_boxes")
        if has_fragment_boxes:
            raise _merge_error("fragmented")
        if len(mdat_positions) != 1:
            raise _merge_error("multiple_mdat")

        box_start, box_len = mdat_positions[0]
        box_end = box_start + box_len
        tracks = [
            ti
            for box in _parse_boxes_bytes(moov)
            if box.type == "trak" and (ti := _parse_track(moov, box)) is not None
        ]

        all_chunks = [offset for t in tracks for offset in t.chunk_offsets]
        if all_chunks:
            min_chunk, max_chunk = min(all_chunks), max(all_chunks)
            if min_chunk < box_start or max_chunk > box_end:
                raise _merge_error("invalid_structure")
            # 裁剪 mdat 头部未引用前缀时，长度同步扣减，避免读穿到下一个 box 或 EOF。
            mdat_start, mdat_len = min_chunk, box_end - min_chunk
        else:
            mdat_start, mdat_len = box_start, box_len

        for t in tracks:
            t.mdat_payload_start = mdat_start
        return ParsedPart(path, ftyp, moov, tracks, mdat_len, mdat_start)
    finally:
        reader.close()


def _iter_esds_descriptors(data: bytes, start: int, end: int) -> Iterator[tuple[int, int, int]]:
    """遍历 ISO 14496-1 ESDS 描述符，产出 (tag, content_start, content_end)。"""
    pos = start
    while pos < end:
        tag = data[pos]
        pos += 1
        length = 0
        while pos < end:
            b = data[pos]
            pos += 1
            length = (length << 7) | (b & 0x7F)
            if not (b & 0x80):
                break
        content_end = min(pos + length, end)
        yield tag, pos, content_end
        pos = content_end


def _extract_audio_dsi(esds: bytes) -> bytes:
    """从 esds 提取 objectTypeIndication + streamType + DecoderSpecificInfo（tag 0x05）。

    跳过 ES_Descriptor(0x03) 与 DecoderConfigDescriptor(0x04) 头部字段，
    忽略 maxBitrate/avgBitrate 等随时长变化的码率统计。
    """
    if len(esds) < 12:
        return b""
    data = esds[12:]  # 跳过 size(4) + 'esds'(4) + version_flags(4)

    def parse_decoder_config(start: int, end: int) -> bytes:
        # DecoderConfigDescriptor 头：objectType(1) + streamType(1) + bufferSizeDB(3) + max/avgBitrate(8) = 13B
        if end - start < 13:
            return b""
        codec_prefix = data[start : start + 2]
        for child_tag, c_start, c_end in _iter_esds_descriptors(data, start + 13, end):
            if child_tag == 0x05:
                return codec_prefix + data[c_start:c_end]
        return codec_prefix

    for tag, start, end in _iter_esds_descriptors(data, 0, len(data)):
        if tag == 0x03:  # ES_Descriptor: ES_ID(2) + flags(1) + optional fields
            if end - start < 3:
                return b""
            flags = data[start + 2]
            pos = start + 3
            if flags & 0x80:  # streamDependenceFlag
                pos += 2
            if flags & 0x40:  # URL_Flag
                if pos >= end:
                    return b""
                pos += 1 + data[pos]
            if flags & 0x20:  # OCRstreamFlag
                pos += 2
            for child_tag, c_start, c_end in _iter_esds_descriptors(data, pos, end):
                if child_tag == 0x04:
                    return parse_decoder_config(c_start, c_end)
        elif tag == 0x04:
            return parse_decoder_config(start, end)
    return b""


def _spec_key(stsd: bytes) -> bytes:
    """提取 stsd 规格比较键，忽略 btrt 等随时长变化的统计字段。"""
    if len(stsd) < 40 or struct.unpack(">I", stsd[12:16])[0] != 1:
        return stsd
    entry = stsd[16:]
    if len(entry) < 36:
        return stsd
    etype = entry[4:8]
    if etype in (b"avc1", b"avc3", b"hvc1", b"hev1", b"vp09", b"av01"):
        prefix, start = b"vid:" + etype, 86
        codec_ids, spec_head = (b"avcC", b"hvcC", b"vpcC", b"av1C"), entry[32:36]
    elif etype in (b"mp4a", b"enca"):
        audio_version = struct.unpack(">H", entry[16:18])[0]
        prefix, start = b"aud:" + etype, {0: 36, 1: 52, 2: 72}.get(audio_version, 36)
        codec_ids = (b"esds",)
        if audio_version == 2 and len(entry) >= 52:
            # AudioSampleEntry v2 的真实采样率(float64)与声道数(uint32)位于 offset 40..52。
            spec_head = entry[40:52]
        else:
            spec_head = entry[24:28] + entry[32:36]
    else:
        return stsd

    codec = b""
    pos = start
    while pos + 8 <= len(entry):
        (size,) = struct.unpack(">I", entry[pos : pos + 4])
        if size < 8 or pos + size > len(entry):
            break
        if entry[pos + 4 : pos + 8] in codec_ids:
            codec = entry[pos : pos + size]
            if etype in (b"mp4a", b"enca"):
                codec = _extract_audio_dsi(codec)
            break
        pos += size
    return prefix + spec_head + codec


def _validate_and_collect_tracks(
    parts: list[ParsedPart],
) -> tuple[list[tuple[int, TrackInfo]], list[tuple[int, TrackInfo]]]:
    vid_parts: list[tuple[int, TrackInfo]] = []
    aud_parts: list[tuple[int, TrackInfo]] = []
    v_spec: tuple[bytes, int] | None = None
    a_spec: tuple[bytes, int] | None = None
    expect_audio: bool | None = None

    for pi, part in enumerate(parts):
        vids = [t for t in part.tracks if t.kind == "video"]
        auds = [t for t in part.tracks if t.kind == "audio"]
        if len(vids) != 1:
            raise _merge_error("video_track_count")
        if len(auds) > 1:
            raise _merge_error("audio_track_count")

        current_v = (_spec_key(vids[0].stsd), _header_timescale(vids[0].mdhd))
        if v_spec is None:
            v_spec = current_v
        elif current_v != v_spec:
            raise _merge_error("video_spec_mismatch")
        vid_parts.append((pi, vids[0]))

        has_audio = bool(auds)
        if expect_audio is None:
            expect_audio = has_audio
        elif has_audio != expect_audio:
            raise _merge_error("missing_audio")

        if auds:
            current_a = (_spec_key(auds[0].stsd), _header_timescale(auds[0].mdhd))
            if a_spec is None:
                a_spec = current_a
            elif current_a != a_spec:
                raise _merge_error("audio_spec_mismatch")
            aud_parts.append((pi, auds[0]))

    return vid_parts, aud_parts


def build_merged_layout(parts: list[ParsedPart]) -> MergedLayout:
    """将 N 个已解析分段合并为逻辑 ``MergedLayout``。"""
    if len(parts) < 2:
        raise _merge_error("need_at_least_two")

    vid_parts, aud_parts = _validate_and_collect_tracks(parts)
    mdat_lens = [p.mdat_payload_len for p in parts]
    ftyp = parts[0].ftyp
    ftyp_len = len(ftyp) + 8
    base_moov = parts[0].moov

    mvhd_ref = None
    extras: list[bytes] = []
    for box in _parse_boxes_bytes(base_moov):
        if box.type == "mvhd":
            mvhd_ref = box
        elif box.type != "trak":
            extras.append(_box_bytes(base_moov, box))
    if mvhd_ref is None:
        raise _merge_error("missing_mvhd")
    mvhd_raw = _box_bytes(base_moov, mvhd_ref)
    mvhd_ts = _header_timescale(mvhd_raw)

    vts, vdur = _sum_duration(vid_parts)
    video_movie_dur = round((vdur / vts) * mvhd_ts) if vts else 0
    if aud_parts:
        ats, adur = _sum_duration(aud_parts)
        audio_movie_dur = round((adur / ats) * mvhd_ts) if ats else 0
    else:
        adur, audio_movie_dur = 0, 0
    movie_duration = max(video_movie_dur, audio_movie_dur)

    def build_once(mdat_starts: list[int], force_co64: bool) -> bytes:
        vmerged = _merge_track(vid_parts, mdat_starts, force_co64)
        vmerged.tkhd = _set_tkhd_duration(vmerged.tkhd, video_movie_dur)
        vmerged.mdhd = _set_mvhd_or_mdhd_duration("mdhd", vmerged.mdhd, vdur)
        traks = [_serialize_track(vmerged)]
        if aud_parts:
            amerged = _merge_track(aud_parts, mdat_starts, force_co64)
            amerged.tkhd = _set_tkhd_duration(amerged.tkhd, audio_movie_dur)
            amerged.mdhd = _set_mvhd_or_mdhd_duration("mdhd", amerged.mdhd, adur)
            traks.append(_serialize_track(amerged))
        new_mvhd = _set_mvhd_or_mdhd_duration("mvhd", mvhd_raw, movie_duration)
        return _box("moov", new_mvhd + b"".join(traks) + b"".join(extras))

    # 第一遍仅用于测量 moov 长度：用各分段自身 mdat_payload_start 让 delta=0，
    # 保证单段 <4GB 的 stco 偏移在试算阶段不会因累加 >4GB 提前触发 32 位溢出。
    dummy_starts = [p.mdat_payload_start for p in parts]

    mdat_total = sum(mdat_lens)
    mdat_header_len = len(_mdat_box_header(mdat_total))
    source_co64 = any(t.co64 for _pi, t in vid_parts + aud_parts)
    first_moov = build_once(dummy_starts, source_co64)
    need_co64 = source_co64 or (ftyp_len + len(first_moov) + mdat_header_len + mdat_total) > _UINT32_MAX
    if need_co64 != source_co64:
        first_moov = build_once(dummy_starts, need_co64)

    real_starts = [ftyp_len + len(first_moov) + mdat_header_len]
    for ln in mdat_lens:
        real_starts.append(real_starts[-1] + ln)
    merged_moov = build_once(real_starts, need_co64)

    header = _box("ftyp", ftyp) + merged_moov
    return MergedLayout(
        header=header,
        parts=[MdatPart(p.path, p.mdat_payload_start, p.mdat_payload_len) for p in parts],
    )
