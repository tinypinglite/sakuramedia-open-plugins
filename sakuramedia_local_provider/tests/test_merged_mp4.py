"""merged_mp4 虚拟合并核心逻辑测试。"""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
from pathlib import Path

import pytest
from sakuramedia_local_provider import merged_mp4 as m


def _have_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _make_part(tmp_path: Path, name: str, duration: int, size: str = "320x240", freq: int = 440) -> Path:
    out = tmp_path / f"{name}.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={duration}:size={size}:rate=30",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={freq}:duration={duration}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-movflags",
            "faststart",
            "-y",
            str(out),
        ],
        check=True,
        capture_output=True,
    )
    return out


def _materialize(layout: m.MergedLayout) -> bytes:
    """把布局完整还原成字节，验证 resolve_range 与布局一致。"""
    data = bytearray()
    for kind, arg, off, ln in layout.resolve_range(0, layout.total_size):
        if kind == "mem":
            assert isinstance(arg, bytes)
            data += arg
        else:
            assert isinstance(arg, str)
            with open(arg, "rb") as f:
                f.seek(off)
                data += f.read(ln)
    return bytes(data)


def _hand_built(layout: m.MergedLayout) -> bytes:
    expected = layout.header + struct.pack(
        ">I4s", 8 + sum(p.payload_len for p in layout.parts), b"mdat"
    )
    for part in layout.parts:
        with open(part.path, "rb") as f:
            f.seek(part.payload_start)
            expected += f.read(part.payload_len)
    return expected


def _box(box_type: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", len(payload) + 8, box_type) + payload


def _synthetic_mp4(
    path: Path,
    *,
    duration: int = 1000,
    timescale: int = 1000,
    mdat_leading_padding: int = 0,
    ctts_v1_offsets: list[tuple[int, int]] | None = None,
    with_audio: bool = False,
    sbgp_v0: tuple[bytes, list[tuple[int, int]]] | None = None,
    sample_count: int = 4,
) -> Path:
    ftyp = _box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    # 先用占位 chunk_offset 构造 moov，再计算精确 mdat 起点重写。
    mdat_payload = b"\x00" * mdat_leading_padding + (b"ABCD" * sample_count)

    def build_moov(chunk_offset: int) -> bytes:
        mvhd_payload = (
            struct.pack(">IIIIII", 0, 0, 0, timescale, duration, 0x00010000) + b"\x00" * 76
        )
        mvhd = _box(b"mvhd", mvhd_payload)

        def make_track(handler: bytes, stsd_entry: bytes, include_ctts: bool, include_sbgp: bool) -> bytes:
            tkhd_payload = struct.pack(">IIIIII", 0, 0, 0, 1, 0, duration) + b"\x00" * 60
            mdhd_payload = struct.pack(">IIIII", 0, 0, 0, timescale, duration) + b"\x00" * 4
            hdlr_payload = b"\x00" * 8 + handler + b"\x00" * 13
            stsd = _box(b"stsd", struct.pack(">II", 0, 1) + stsd_entry)
            stts = _box(b"stts", struct.pack(">IIII", 0, 1, sample_count, duration // sample_count))
            stsc = _box(b"stsc", struct.pack(">IIIII", 0, 1, 1, sample_count, 1))
            stsz = _box(b"stsz", struct.pack(">III", 0, 4, sample_count))
            stco = _box(b"stco", struct.pack(">III", 0, 1, chunk_offset))
            stbl_parts = [stsd, stts, stsc, stsz, stco]
            if include_ctts and ctts_v1_offsets:
                body = b"".join(struct.pack(">Ii", cnt, off) for cnt, off in ctts_v1_offsets)
                stbl_parts.append(_box(b"ctts", struct.pack(">II", 1 << 24, len(ctts_v1_offsets)) + body))
            if include_sbgp and sbgp_v0 is not None:
                gtype, entries = sbgp_v0
                stbl_parts.append(_box(b"sgpd", b"\x00" * 12 + gtype))
                body = b"".join(struct.pack(">II", cnt, idx) for cnt, idx in entries)
                stbl_parts.append(_box(b"sbgp", struct.pack(">I4sI", 0, gtype, len(entries)) + body))
            stbl = _box(b"stbl", b"".join(stbl_parts))
            minf = _box(b"minf", stbl)
            mdia = _box(b"mdia", _box(b"mdhd", mdhd_payload) + _box(b"hdlr", hdlr_payload) + minf)
            return _box(b"trak", _box(b"tkhd", tkhd_payload) + mdia)

        video_entry = _box(b"avc1", b"\x00" * 24 + struct.pack(">HH", 320, 240) + b"\x00" * 50)
        tracks = [make_track(b"vide", video_entry, include_ctts=True, include_sbgp=not with_audio)]
        if with_audio:
            audio_entry = _box(
                b"mp4a", b"\x00" * 16 + struct.pack(">HH", 2, 16) + b"\x00" * 4 + struct.pack(">I", 44100 << 16)
            )
            tracks.append(make_track(b"soun", audio_entry, include_ctts=False, include_sbgp=True))
        return _box(b"moov", mvhd + b"".join(tracks))

    probe_moov = build_moov(0)
    real_chunk_offset = len(ftyp) + len(probe_moov) + 8 + mdat_leading_padding
    real_moov = build_moov(real_chunk_offset)
    path.write_bytes(ftyp + real_moov + _box(b"mdat", mdat_payload))
    return path


def test_parse_file_rejects_multiple_mdat_boxes(tmp_path: Path) -> None:
    path = tmp_path / "multiple-mdat.mp4"
    path.write_bytes(
        _box(b"ftyp", b"isom")
        + _box(b"moov")
        + _box(b"mdat", b"first")
        + _box(b"mdat", b"second")
    )

    with pytest.raises(m.Mp4MergeError, match="单个 mdat") as exc:
        m.parse_file(str(path))
    assert exc.value.i18n_key == "storage.error.merged_mp4.multiple_mdat"


def test_parse_file_rejects_fragmented_mp4(tmp_path: Path) -> None:
    path = tmp_path / "fragmented.mp4"
    path.write_bytes(
        _box(b"ftyp", b"isom")
        + _box(b"moov")
        + _box(b"moof")
        + _box(b"mdat", b"fragment")
    )

    with pytest.raises(m.Mp4MergeError, match="分片 MP4") as exc:
        m.parse_file(str(path))
    assert exc.value.i18n_key == "storage.error.merged_mp4.fragmented"


def test_parse_file_trims_mdat_prefix_and_reduces_payload_len(tmp_path: Path) -> None:
    path = _synthetic_mp4(tmp_path / "padded.mp4", mdat_leading_padding=16, sample_count=4)
    part = m.parse_file(str(path))

    # 原始 mdat payload 是 16 字节填充 + 16 字节真实样本；裁剪前缀后长度必须同步扣掉 16 字节，不能读穿 EOF。
    assert part.mdat_payload_len == 16
    assert part.mdat_payload_start + part.mdat_payload_len == path.stat().st_size


def test_sbgp_box_preserves_grouping_type_entry_count_and_uncovered_tail(tmp_path: Path) -> None:
    p1 = _synthetic_mp4(
        tmp_path / "s1.mp4",
        sample_count=4,
        sbgp_v0=(b"roll", [(3, 1)]),  # 故意少覆盖 1 个尾样本
    )
    p2 = _synthetic_mp4(
        tmp_path / "s2.mp4",
        sample_count=4,
        sbgp_v0=(b"roll", [(4, 1)]),
    )
    layout = m.build_merged_layout([m.parse_file(str(p1)), m.parse_file(str(p2))])
    out = tmp_path / "merged.mp4"
    out.write_bytes(_materialize(layout))

    reparsed = m.parse_file(str(out))
    sbgp = reparsed.tracks[0].sbgps[0]
    assert sbgp.version == 0
    assert sbgp.grouping_type == b"roll"
    # 第一段 3 个样本在组 1 + 补齐 1 个未覆盖尾样本在组 0 + 第二段 4 个样本在组 1。
    assert sbgp.entries == ((3, 1), (1, 0), (4, 1))


def test_ctts_v1_negative_offsets_are_preserved(tmp_path: Path) -> None:
    p1 = _synthetic_mp4(tmp_path / "c1.mp4", ctts_v1_offsets=[(2, -1001), (2, 500)])
    p2 = _synthetic_mp4(tmp_path / "c2.mp4", ctts_v1_offsets=[(4, -250)])
    layout = m.build_merged_layout([m.parse_file(str(p1)), m.parse_file(str(p2))])
    out = tmp_path / "merged_ctts.mp4"
    out.write_bytes(_materialize(layout))

    reparsed = m.parse_file(str(out))
    video = reparsed.tracks[0]
    assert video.ctts_version == 1
    assert video.ctts == [(2, -1001), (2, 500), (4, -250)]


def test_v0_duration_overflow_upgrades_to_v1_without_crashing(tmp_path: Path) -> None:
    # 每段时长 3_000_000_000（< 2^32），合并后 6_000_000_000 超过 32 位上限，应自动升级到 v1。
    p1 = _synthetic_mp4(tmp_path / "d1.mp4", duration=3_000_000_000, timescale=1_000_000)
    p2 = _synthetic_mp4(tmp_path / "d2.mp4", duration=3_000_000_000, timescale=1_000_000)
    layout = m.build_merged_layout([m.parse_file(str(p1)), m.parse_file(str(p2))])
    out = tmp_path / "merged_v1.mp4"
    out.write_bytes(_materialize(layout))

    reparsed = m.parse_file(str(out))
    mdhd_raw = reparsed.tracks[0].mdhd
    assert mdhd_raw[8] == 1
    assert m._mdhd_duration(mdhd_raw) == 6_000_000_000
    mvhd_box = next(b for b in m._parse_boxes_bytes(reparsed.moov) if b.type == "mvhd")
    mvhd_raw = m._box_bytes(reparsed.moov, mvhd_box)
    assert mvhd_raw[8] == 1
    assert struct.unpack(">Q", mvhd_raw[32:40])[0] == 6_000_000_000


def test_mixed_audio_presence_first_part_silent_is_rejected_with_mismatched_spec(
    tmp_path: Path,
) -> None:
    p1 = _synthetic_mp4(tmp_path / "no_audio.mp4", with_audio=False)
    p2 = _synthetic_mp4(tmp_path / "with_audio.mp4", with_audio=True)

    with pytest.raises(m.Mp4MergeError) as exc:
        m.build_merged_layout([m.parse_file(str(p1)), m.parse_file(str(p2))])

    assert exc.value.error_code == "merged_mp4_mismatched_spec"
    assert exc.value.i18n_key == "storage.error.merged_mp4.missing_audio"


def test_merging_sub_4gib_stco_parts_over_4gib_total_upgrades_to_co64(tmp_path: Path) -> None:
    p1 = m.parse_file(str(_synthetic_mp4(tmp_path / "big1.mp4")))
    p2 = m.parse_file(str(_synthetic_mp4(tmp_path / "big2.mp4")))
    # 模拟两段各 2.5 GiB 的 stco 分段（单段 <4 GiB、合并后 5 GiB > 4 GiB）。
    two_point_five_gib = 2_500_000_000
    large_parts = [
        m.ParsedPart(p1.path, p1.ftyp, p1.moov, p1.tracks, two_point_five_gib, p1.mdat_payload_start),
        m.ParsedPart(p2.path, p2.ftyp, p2.moov, p2.tracks, two_point_five_gib, p2.mdat_payload_start),
    ]

    layout = m.build_merged_layout(large_parts)

    assert b"co64" in layout.header
    assert b"stco" not in layout.header
    assert layout.total_size == len(layout.header) + 16 + two_point_five_gib * 2


def test_extract_audio_dsi_parses_esds_and_rejects_mismatched_aac_profile() -> None:
    def make_esds(dsi: bytes, avg_bitrate: int) -> bytes:
        # tag 0x05 DecoderSpecificInfo
        dsi_desc = bytes([0x05, len(dsi)]) + dsi
        # tag 0x04 DecoderConfigDescriptor (13B header + dsi_desc)
        dcd_body = (
            bytes([0x40, 0x15, 0x00, 0x00, 0x00])
            + struct.pack(">II", avg_bitrate, avg_bitrate)
            + dsi_desc
        )
        dcd_desc = bytes([0x04, len(dcd_body)]) + dcd_body
        # tag 0x03 ES_Descriptor (ES_ID=2, flags=0 + dcd_desc)
        es_body = struct.pack(">HB", 2, 0) + dcd_desc
        es_desc = bytes([0x03, len(es_body)]) + es_body
        return _box(b"esds", b"\x00\x00\x00\x00" + es_desc)

    aac_lc_low_br = make_esds(b"\x12\x10", avg_bitrate=96_000)
    aac_lc_high_br = make_esds(b"\x12\x10", avg_bitrate=192_000)
    aac_main = make_esds(b"\x0a\x10", avg_bitrate=192_000)

    # 同配置不同码率应视为同规格；不同 AudioSpecificConfig（AAC-LC vs AAC-Main）必须区分。
    assert m._extract_audio_dsi(aac_lc_low_br) == b"\x40\x15\x12\x10"
    assert m._extract_audio_dsi(aac_lc_low_br) == m._extract_audio_dsi(aac_lc_high_br)
    assert m._extract_audio_dsi(aac_lc_high_br) != m._extract_audio_dsi(aac_main)


def test_parse_file_rejects_symlink(tmp_path: Path) -> None:
    real = _synthetic_mp4(tmp_path / "real.mp4")
    link = tmp_path / "link.mp4"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlink creation is unavailable")

    with pytest.raises(OSError):
        m.parse_file(str(link))


@pytest.mark.skipif(not _have_ffmpeg(), reason="需要 ffmpeg/ffprobe 生成并校验测试 mp4")
class TestMergedMp4Build:
    def test_layout_materializes_and_decodes_cleanly_with_ffprobe(self, tmp_path: Path) -> None:
        p1 = _make_part(tmp_path, "p1", 2)
        p2 = _make_part(tmp_path, "p2", 3)
        parts = [m.parse_file(str(p1)), m.parse_file(str(p2))]
        layout = m.build_merged_layout(parts)

        assert layout.total_size == len(layout.header) + 8 + sum(
            p.payload_len for p in layout.parts
        )
        materialized = _materialize(layout)
        assert materialized == _hand_built(layout)

        merged_file = tmp_path / "merged.mp4"
        merged_file.write_bytes(materialized)

        # 验证合并后的 sbgp 保持有效 grouping_type（不被写坏）。
        reparsed = m.parse_file(str(merged_file))
        audio_track = next(t for t in reparsed.tracks if t.kind == "audio")
        assert audio_track.sbgps
        assert audio_track.sbgps[0].grouping_type == b"roll"

        # 真用 ffprobe 检查封装时长与流信息，再用 ffmpeg 全量解码验证无报错。
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(merged_file)],
            check=True,
            capture_output=True,
            text=True,
        )
        info = json.loads(probe.stdout)
        assert float(info["format"]["duration"]) == pytest.approx(5.0, abs=0.25)
        assert {s["codec_type"] for s in info["streams"]} == {"video", "audio"}

        decode = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(merged_file), "-f", "null", "-"],
            check=True,
            capture_output=True,
            text=True,
        )
        assert decode.stderr == ""

    def test_mismatched_aac_profile_rejected_on_real_ffmpeg_parts(self, tmp_path: Path) -> None:
        def make_with_profile(name: str, profile: str) -> Path:
            out = tmp_path / f"{name}.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=duration=1:size=320x240:rate=30",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-profile:a",
                    profile,
                    "-movflags",
                    "faststart",
                    "-y",
                    str(out),
                ],
                check=True,
                capture_output=True,
            )
            return out

        p1 = m.parse_file(str(make_with_profile("lc", "aac_low")))
        p2 = m.parse_file(str(make_with_profile("main", "aac_main")))
        with pytest.raises(m.Mp4MergeError) as exc:
            m.build_merged_layout([p1, p2])
        assert exc.value.error_code == "merged_mp4_mismatched_spec"
        assert exc.value.i18n_key == "storage.error.merged_mp4.audio_spec_mismatch"

    def test_partial_ranges_align(self, tmp_path: Path) -> None:
        p1 = _make_part(tmp_path, "p1", 2)
        p2 = _make_part(tmp_path, "p2", 3)
        layout = m.build_merged_layout([m.parse_file(str(p1)), m.parse_file(str(p2))])
        full = _hand_built(layout)

        for start, end in [
            (0, 100),
            (len(layout.header) - 10, len(layout.header) + 10),
            (layout.mdat_payload_start, layout.mdat_payload_start + 500),
            (layout.total_size - 100, layout.total_size),
        ]:
            data = bytearray()
            for kind, arg, off, ln in layout.resolve_range(start, end):
                if kind == "mem":
                    assert isinstance(arg, bytes)
                    data += arg
                else:
                    assert isinstance(arg, str)
                    with open(arg, "rb") as f:
                        f.seek(off)
                        data += f.read(ln)
            assert bytes(data) == full[start:end]

    def test_need_at_least_two_parts(self, tmp_path: Path) -> None:
        p1 = _make_part(tmp_path, "p1", 2)
        with pytest.raises(m.Mp4MergeError):
            m.build_merged_layout([m.parse_file(str(p1))])

    def test_mismatched_spec_rejected(self, tmp_path: Path) -> None:
        p1 = _make_part(tmp_path, "p1", 2)
        p2 = _make_part(tmp_path, "p2", 2, size="640x480")
        with pytest.raises(m.Mp4MergeError) as exc:
            m.build_merged_layout([m.parse_file(str(p1)), m.parse_file(str(p2))])
        assert exc.value.error_code == "merged_mp4_mismatched_spec"

    def test_header_contains_merged_moov(self, tmp_path: Path) -> None:
        p1 = _make_part(tmp_path, "p1", 2)
        p2 = _make_part(tmp_path, "p2", 3)
        layout = m.build_merged_layout([m.parse_file(str(p1)), m.parse_file(str(p2))])
        assert layout.header[4:8] == b"ftyp"
        assert b"moov" in layout.header
