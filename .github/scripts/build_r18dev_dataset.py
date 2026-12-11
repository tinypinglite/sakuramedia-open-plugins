#!/usr/bin/env python3
"""将 R18.dev 官方 PostgreSQL dump 流式裁剪为精简只读 SQLite 数据集。

输入为 ``r18dotdev_dump_YYYY-MM-DD.sql.gz``（或未压缩 ``.sql``），输出：
- ``r18dev.sqlite3.gz``：仅保留 FANZA AV 视频（``site_id = 2`` 且 ``service_code``
  为 ``digital`` / ``mono`` / ``rental``），合并同番号多发行版本并内联关联 ID；
- ``dataset-manifest.json``：包含 dump 日期、体积与 SHA-256，供插件增量检查。
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TextIO

SCHEMA_VERSION = 1
DEFAULT_REPO = "tinypinglite/sakuramedia-open-plugins"
DEFAULT_RELEASE_TAG = "r18dev-dataset"
ASSET_NAME = "r18dev.sqlite3.gz"
MANIFEST_NAME = "dataset-manifest.json"
FANZA_SITE_ID = 2
AV_SERVICE_PRIORITY = {"digital": 0, "mono": 1, "rental": 2}
MAX_MERGE_RELEASE_GAP_DAYS = 730

_COPY_RE = re.compile(r"^COPY public\.([a-z0-9_]+) \((.+)\) FROM stdin;$")
_DUMP_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_SPLIT_RIGHT_RE = re.compile(r"^([A-Z]*)0*(\d+)([A-Z]*)$")
_COMPACT_CODE_RE = re.compile(r"^(\d*[A-Z]+)0*(\d+)([A-Z]*)$")
_GALLERY_NUM_RE = re.compile(r"^(?P<prefix>.*?-)(?P<num>\d+)$")

_NEEDED_TABLES = frozenset(
    {
        "derived_maker",
        "derived_series",
        "derived_director",
        "derived_actress",
        "derived_category",
        "derived_video",
        "derived_video_actress",
        "derived_video_director",
        "derived_video_category",
    }
)

_PG_SIMPLE_ESCAPES = {
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    "\\": b"\\",
}


@dataclass
class VideoRecord:
    content_id: str
    dvd_id: str | None
    dvd_key: str | None
    service_priority: int
    title_ja: str | None
    title_en: str | None
    release_date: str | None
    runtime_mins: int | None
    maker_id: int | None
    series_id: int | None
    jacket_path: str | None
    gallery_first: str | None
    gallery_last: str | None
    actress_ids: tuple[int, ...] = ()
    director_ids: tuple[int, ...] = ()
    category_ids: tuple[int, ...] = ()


def decode_copy_field(raw: str) -> str | None:
    """解码 PostgreSQL ``COPY`` 文本字段（``\\N`` 表示 NULL）。"""
    if raw == r"\N":
        return None
    if "\\" not in raw:
        return raw

    out = bytearray()
    index = 0
    length = len(raw)
    while index < length:
        char = raw[index]
        if char != "\\":
            out.extend(char.encode("utf-8"))
            index += 1
            continue

        index += 1
        if index >= length:
            out.extend(b"\\")
            break

        escaped = raw[index]
        simple = _PG_SIMPLE_ESCAPES.get(escaped)
        if simple is not None:
            out.extend(simple)
            index += 1
            continue

        if escaped in "01234567":
            end = index + 1
            while end < length and end < index + 3 and raw[end] in "01234567":
                end += 1
            out.append(int(raw[index:end], 8))
            index = end
            continue

        if escaped == "x" and index + 2 < length:
            hex_part = raw[index + 1 : index + 3]
            if all(ch in "0123456789abcdefABCDEF" for ch in hex_part):
                out.append(int(hex_part, 16))
                index += 3
                continue

        out.extend(escaped.encode("utf-8"))
        index += 1

    return out.decode("utf-8", errors="replace")


def canonical_dvd_key(value: str | None) -> str | None:
    """生成用于索引与去重的归一化番号键（例如 ``SSIS-001`` -> ``SSIS-1``）。"""
    cleaned = (value or "").strip().upper()
    if not cleaned:
        return None
    if "-" in cleaned or "_" in cleaned or " " in cleaned:
        parts = [part for part in re.split(r"[-_\s]+", cleaned) if part]
        if len(parts) >= 2:
            left = re.sub(r"[^A-Z0-9]", "", "".join(parts[:-1]))
            right = re.sub(r"[^A-Z0-9]", "", parts[-1])
            matched = _SPLIT_RIGHT_RE.fullmatch(right)
            if left and matched:
                return (
                    f"{left}-{matched.group(1)}"
                    f"{int(matched.group(2))}{matched.group(3)}"
                )
    compact = re.sub(r"[^A-Z0-9]", "", cleaned)
    if not compact:
        return None
    matched = _COMPACT_CODE_RE.fullmatch(compact)
    if matched:
        return f"{matched.group(1)}-{int(matched.group(2))}{matched.group(3)}"
    return compact


def encode_gallery_spec(
    jacket_path: str | None,
    gallery_first: str | None,
    gallery_last: str | None,
) -> str | None:
    """将剧照首尾路径压缩为无损模板，省略与封面相同的目录前缀。"""
    first = (gallery_first or "").strip()
    last = (gallery_last or "").strip()
    if not first:
        return None
    if not last or last == first:
        return f"!{first}"

    first_match = _GALLERY_NUM_RE.fullmatch(first)
    last_match = _GALLERY_NUM_RE.fullmatch(last)
    if (
        first_match is None
        or last_match is None
        or first_match.group("prefix") != last_match.group("prefix")
    ):
        return f"!{first}"

    first_num = first_match.group("num")
    last_num = last_match.group("num")
    if int(first_num) > int(last_num):
        return f"!{first}"

    prefix = first_match.group("prefix")
    if jacket_path and "/" in jacket_path:
        jacket_dir = jacket_path.rsplit("/", 1)[0] + "/"
        if prefix.startswith(jacket_dir):
            return f"={prefix[len(jacket_dir):]}|{first_num}|{last_num}"
    return f"{prefix}|{first_num}|{last_num}"


def _parse_int(value: str | None) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _merge_video_fields(primary: VideoRecord, secondary: VideoRecord) -> None:
    """用次选版本补齐首选版本缺失的字段，不覆盖已有值。"""
    if not primary.dvd_id and secondary.dvd_id:
        primary.dvd_id = secondary.dvd_id
        primary.dvd_key = secondary.dvd_key
    if not primary.title_ja and secondary.title_ja:
        primary.title_ja = secondary.title_ja
    if not primary.title_en and secondary.title_en:
        primary.title_en = secondary.title_en
    if not primary.release_date and secondary.release_date:
        primary.release_date = secondary.release_date
    if (primary.runtime_mins is None or primary.runtime_mins <= 0) and (
        secondary.runtime_mins is not None and secondary.runtime_mins > 0
    ):
        primary.runtime_mins = secondary.runtime_mins
    if primary.maker_id is None and secondary.maker_id is not None:
        primary.maker_id = secondary.maker_id
    if primary.series_id is None and secondary.series_id is not None:
        primary.series_id = secondary.series_id
    if not primary.jacket_path and secondary.jacket_path:
        primary.jacket_path = secondary.jacket_path
    if not primary.gallery_first and secondary.gallery_first:
        primary.gallery_first = secondary.gallery_first
        primary.gallery_last = secondary.gallery_last
    if not primary.actress_ids and secondary.actress_ids:
        primary.actress_ids = secondary.actress_ids
    if not primary.director_ids and secondary.director_ids:
        primary.director_ids = secondary.director_ids
    if not primary.category_ids and secondary.category_ids:
        primary.category_ids = secondary.category_ids


def _are_compatible_editions(left: VideoRecord, right: VideoRecord) -> bool:
    """判定同 ``dvd_key`` 两条记录是否为同一影片的不同发行版本。"""
    if (
        left.maker_id is not None
        and right.maker_id is not None
        and left.maker_id != right.maker_id
    ):
        return False
    left_date = _parse_iso_date(left.release_date)
    right_date = _parse_iso_date(right.release_date)
    return not (
        left_date is not None
        and right_date is not None
        and abs((left_date - right_date).days) > MAX_MERGE_RELEASE_GAP_DAYS
    )


def _edition_rank(record: VideoRecord) -> tuple[int, int, int, int, str]:
    return (
        record.service_priority,
        0 if record.gallery_first else 1,
        0 if record.title_ja else 1,
        0 if record.jacket_path else 1,
        record.content_id,
    )


def _merge_by_dvd_key(videos: Iterable[VideoRecord]) -> list[VideoRecord]:
    grouped: dict[str, list[VideoRecord]] = {}
    without_dvd: list[VideoRecord] = []
    for record in videos:
        if record.dvd_key:
            grouped.setdefault(record.dvd_key, []).append(record)
        else:
            without_dvd.append(record)

    merged: list[VideoRecord] = []
    for records in grouped.values():
        if len(records) == 1:
            merged.append(records[0])
            continue
        clusters: list[VideoRecord] = []
        for candidate in sorted(records, key=_edition_rank):
            target = next(
                (
                    existing
                    for existing in clusters
                    if _are_compatible_editions(existing, candidate)
                ),
                None,
            )
            if target is None:
                clusters.append(candidate)
            else:
                _merge_video_fields(target, candidate)
        merged.extend(clusters)

    merged.extend(without_dvd)
    return merged


def _open_dump_text(path: Path) -> TextIO:
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def _parse_columns(raw_columns: str) -> dict[str, int]:
    names = [part.strip().strip('"') for part in raw_columns.split(",")]
    return {name: idx for idx, name in enumerate(names)}


def _skip_copy_block(stream: TextIO) -> None:
    for line in stream:
        if line in ("\\.\n", "\\.\r\n", "\\."):
            return


def _iter_copy_rows(stream: TextIO) -> Iterable[list[str]]:
    for line in stream:
        stripped = line.rstrip("\r\n")
        if stripped == r"\.":
            return
        yield stripped.split("\t")


def _join_ids(ids: tuple[int, ...]) -> str | None:
    if not ids:
        return None
    return ",".join(str(item) for item in ids)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _infer_dump_date(dump_path: Path, explicit_date: str | None) -> str:
    if explicit_date:
        date.fromisoformat(explicit_date)
        return explicit_date
    matched = _DUMP_DATE_RE.search(dump_path.name)
    if matched:
        return matched.group(1)
    return datetime.now(timezone.utc).date().isoformat()


def build_dataset(
    *,
    dump_path: Path,
    output_dir: Path,
    dump_date: str | None = None,
    source_url: str = "",
    download_url: str = "",
    min_videos: int = 1,
) -> dict[str, object]:
    """从官方 PG dump 构建精简 SQLite、gzip 压缩包与 manifest JSON。"""
    resolved_dump_date = _infer_dump_date(dump_path, dump_date)
    output_dir.mkdir(parents=True, exist_ok=True)
    sqlite_path = output_dir / "r18dev.sqlite3"
    gzip_path = output_dir / ASSET_NAME
    manifest_path = output_dir / MANIFEST_NAME
    sqlite_path.unlink(missing_ok=True)
    gzip_path.unlink(missing_ok=True)

    makers: dict[int, tuple[str | None, str | None]] = {}
    series: dict[int, tuple[str | None, str | None]] = {}
    directors: dict[int, tuple[str | None, str | None]] = {}
    actresses: dict[int, tuple[str | None, str | None]] = {}
    categories: dict[int, tuple[str | None, str | None]] = {}
    videos_by_cid: dict[str, VideoRecord] = {}
    actress_links: dict[str, list[tuple[int, int]]] = {}
    director_links: dict[str, list[int]] = {}
    category_links: dict[str, list[int]] = {}

    with _open_dump_text(dump_path) as stream:
        for line in stream:
            if not line.startswith("COPY public."):
                continue
            matched = _COPY_RE.match(line.rstrip("\r\n"))
            if matched is None:
                continue
            table = matched.group(1)
            if table not in _NEEDED_TABLES:
                _skip_copy_block(stream)
                continue
            cols = _parse_columns(matched.group(2))

            if table == "derived_maker":
                id_i, ja_i, en_i = cols["id"], cols["name_ja"], cols["name_en"]
                for row in _iter_copy_rows(stream):
                    item_id = _parse_int(decode_copy_field(row[id_i]))
                    if item_id is not None:
                        makers[item_id] = (
                            _clean_text(decode_copy_field(row[ja_i])),
                            _clean_text(decode_copy_field(row[en_i])),
                        )
            elif table == "derived_series":
                id_i, ja_i, en_i = cols["id"], cols["name_ja"], cols["name_en"]
                for row in _iter_copy_rows(stream):
                    item_id = _parse_int(decode_copy_field(row[id_i]))
                    if item_id is not None:
                        series[item_id] = (
                            _clean_text(decode_copy_field(row[ja_i])),
                            _clean_text(decode_copy_field(row[en_i])),
                        )
            elif table == "derived_director":
                id_i = cols["id"]
                kanji_i = cols["name_kanji"]
                romaji_i = cols["name_romaji"]
                for row in _iter_copy_rows(stream):
                    item_id = _parse_int(decode_copy_field(row[id_i]))
                    if item_id is not None:
                        directors[item_id] = (
                            _clean_text(decode_copy_field(row[kanji_i])),
                            _clean_text(decode_copy_field(row[romaji_i])),
                        )
            elif table == "derived_actress":
                id_i = cols["id"]
                kanji_i = cols["name_kanji"]
                romaji_i = cols["name_romaji"]
                for row in _iter_copy_rows(stream):
                    item_id = _parse_int(decode_copy_field(row[id_i]))
                    if item_id is not None:
                        actresses[item_id] = (
                            _clean_text(decode_copy_field(row[kanji_i])),
                            _clean_text(decode_copy_field(row[romaji_i])),
                        )
            elif table == "derived_category":
                id_i, ja_i, en_i = cols["id"], cols["name_ja"], cols["name_en"]
                for row in _iter_copy_rows(stream):
                    item_id = _parse_int(decode_copy_field(row[id_i]))
                    if item_id is not None:
                        categories[item_id] = (
                            _clean_text(decode_copy_field(row[ja_i])),
                            _clean_text(decode_copy_field(row[en_i])),
                        )
            elif table == "derived_video":
                cid_i = cols["content_id"]
                dvd_i = cols["dvd_id"]
                tja_i = cols["title_ja"]
                ten_i = cols["title_en"]
                run_i = cols["runtime_mins"]
                rel_i = cols["release_date"]
                maker_i = cols["maker_id"]
                series_i = cols["series_id"]
                jacket_i = cols["jacket_full_url"]
                gfirst_i = cols["gallery_full_first"]
                glast_i = cols["gallery_full_last"]
                site_i = cols["site_id"]
                service_i = cols["service_code"]
                for row in _iter_copy_rows(stream):
                    site_id = _parse_int(decode_copy_field(row[site_i]))
                    if site_id != FANZA_SITE_ID:
                        continue
                    service = _clean_text(decode_copy_field(row[service_i]))
                    prio = AV_SERVICE_PRIORITY.get(service or "")
                    if prio is None:
                        continue
                    content_id = _clean_text(decode_copy_field(row[cid_i]))
                    if not content_id:
                        continue
                    dvd_id = _clean_text(decode_copy_field(row[dvd_i]))
                    candidate = VideoRecord(
                        content_id=content_id,
                        dvd_id=dvd_id,
                        dvd_key=canonical_dvd_key(dvd_id),
                        service_priority=prio,
                        title_ja=_clean_text(decode_copy_field(row[tja_i])),
                        title_en=_clean_text(decode_copy_field(row[ten_i])),
                        release_date=_clean_text(decode_copy_field(row[rel_i])),
                        runtime_mins=_parse_int(decode_copy_field(row[run_i])),
                        maker_id=_parse_int(decode_copy_field(row[maker_i])),
                        series_id=_parse_int(decode_copy_field(row[series_i])),
                        jacket_path=_clean_text(decode_copy_field(row[jacket_i])),
                        gallery_first=_clean_text(decode_copy_field(row[gfirst_i])),
                        gallery_last=_clean_text(decode_copy_field(row[glast_i])),
                    )
                    existing = videos_by_cid.get(content_id)
                    if existing is None:
                        videos_by_cid[content_id] = candidate
                    elif _edition_rank(candidate) < _edition_rank(existing):
                        _merge_video_fields(candidate, existing)
                        videos_by_cid[content_id] = candidate
                    else:
                        _merge_video_fields(existing, candidate)
            elif table == "derived_video_actress":
                cid_i = cols["content_id"]
                aid_i = cols["actress_id"]
                ord_i = cols.get("ordinality")
                for row in _iter_copy_rows(stream):
                    cid = decode_copy_field(row[cid_i])
                    if not cid or cid not in videos_by_cid:
                        continue
                    aid = _parse_int(decode_copy_field(row[aid_i]))
                    if aid is None:
                        continue
                    order = (
                        _parse_int(decode_copy_field(row[ord_i]))
                        if ord_i is not None
                        else None
                    )
                    actress_links.setdefault(cid, []).append(
                        (order if order is not None else 999999, aid)
                    )
            elif table == "derived_video_director":
                cid_i = cols["content_id"]
                did_i = cols["director_id"]
                for row in _iter_copy_rows(stream):
                    cid = decode_copy_field(row[cid_i])
                    if not cid or cid not in videos_by_cid:
                        continue
                    did = _parse_int(decode_copy_field(row[did_i]))
                    if did is not None:
                        director_links.setdefault(cid, []).append(did)
            elif table == "derived_video_category":
                cid_i = cols["content_id"]
                cat_i = cols["category_id"]
                for row in _iter_copy_rows(stream):
                    cid = decode_copy_field(row[cid_i])
                    if not cid or cid not in videos_by_cid:
                        continue
                    cat_id = _parse_int(decode_copy_field(row[cat_i]))
                    if cat_id is not None:
                        category_links.setdefault(cid, []).append(cat_id)

    for cid, record in videos_by_cid.items():
        if cid in actress_links:
            ordered = sorted(actress_links[cid], key=lambda item: (item[0], item[1]))
            record.actress_ids = tuple(dict.fromkeys(aid for _, aid in ordered))
        if cid in director_links:
            record.director_ids = tuple(dict.fromkeys(director_links[cid]))
        if cid in category_links:
            record.category_ids = tuple(dict.fromkeys(category_links[cid]))
    actress_links.clear()
    director_links.clear()
    category_links.clear()

    merged_videos = _merge_by_dvd_key(videos_by_cid.values())
    videos_by_cid.clear()
    if len(merged_videos) < min_videos:
        raise RuntimeError(
            f"有效 AV 影片数过少: {len(merged_videos)} < {min_videos}"
        )

    used_makers: set[int] = set()
    used_series: set[int] = set()
    used_directors: set[int] = set()
    used_actresses: set[int] = set()
    used_categories: set[int] = set()
    for record in merged_videos:
        if record.maker_id is not None:
            used_makers.add(record.maker_id)
        if record.series_id is not None:
            used_series.add(record.series_id)
        used_directors.update(record.director_ids)
        used_actresses.update(record.actress_ids)
        used_categories.update(record.category_ids)

    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA page_size = 4096")
        conn.executescript(
            """
            CREATE TABLE _meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE makers (
                id INTEGER PRIMARY KEY,
                name_ja TEXT,
                name_en TEXT
            );
            CREATE TABLE series (
                id INTEGER PRIMARY KEY,
                name_ja TEXT,
                name_en TEXT
            );
            CREATE TABLE directors (
                id INTEGER PRIMARY KEY,
                name_kanji TEXT,
                name_romaji TEXT
            );
            CREATE TABLE actresses (
                id INTEGER PRIMARY KEY,
                name_kanji TEXT,
                name_romaji TEXT
            );
            CREATE TABLE categories (
                id INTEGER PRIMARY KEY,
                name_ja TEXT,
                name_en TEXT
            );
            CREATE TABLE videos (
                content_id TEXT PRIMARY KEY,
                dvd_id TEXT,
                dvd_key TEXT,
                title_ja TEXT,
                title_en TEXT,
                release_date TEXT,
                runtime_mins INTEGER,
                maker_id INTEGER,
                series_id INTEGER,
                jacket_path TEXT,
                gallery_spec TEXT,
                actress_ids TEXT,
                director_ids TEXT,
                category_ids TEXT
            ) WITHOUT ROWID;
            """
        )

        conn.executemany(
            "INSERT INTO _meta (key, value) VALUES (?, ?)",
            [
                ("schema_version", str(SCHEMA_VERSION)),
                ("dump_date", resolved_dump_date),
                ("built_at", built_at),
                ("video_count", str(len(merged_videos))),
            ],
        )
        conn.executemany(
            "INSERT INTO makers (id, name_ja, name_en) VALUES (?, ?, ?)",
            ((mid, *makers[mid]) for mid in sorted(used_makers) if mid in makers),
        )
        conn.executemany(
            "INSERT INTO series (id, name_ja, name_en) VALUES (?, ?, ?)",
            ((sid, *series[sid]) for sid in sorted(used_series) if sid in series),
        )
        conn.executemany(
            "INSERT INTO directors (id, name_kanji, name_romaji) VALUES (?, ?, ?)",
            (
                (did, *directors[did])
                for did in sorted(used_directors)
                if did in directors
            ),
        )
        conn.executemany(
            "INSERT INTO actresses (id, name_kanji, name_romaji) VALUES (?, ?, ?)",
            (
                (aid, *actresses[aid])
                for aid in sorted(used_actresses)
                if aid in actresses
            ),
        )
        conn.executemany(
            "INSERT INTO categories (id, name_ja, name_en) VALUES (?, ?, ?)",
            (
                (cid, *categories[cid])
                for cid in sorted(used_categories)
                if cid in categories
            ),
        )

        batch: list[tuple[object, ...]] = []
        for record in merged_videos:
            batch.append(
                (
                    record.content_id,
                    record.dvd_id,
                    record.dvd_key,
                    record.title_ja,
                    record.title_en,
                    record.release_date,
                    record.runtime_mins,
                    record.maker_id,
                    record.series_id,
                    record.jacket_path,
                    encode_gallery_spec(
                        record.jacket_path,
                        record.gallery_first,
                        record.gallery_last,
                    ),
                    _join_ids(record.actress_ids),
                    _join_ids(record.director_ids),
                    _join_ids(record.category_ids),
                )
            )
            if len(batch) >= 20000:
                conn.executemany(
                    "INSERT INTO videos VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    batch,
                )
                batch.clear()
        if batch:
            conn.executemany(
                "INSERT INTO videos VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                batch,
            )

        conn.execute(
            "CREATE INDEX idx_videos_dvd_key ON videos(dvd_key) "
            "WHERE dvd_key IS NOT NULL"
        )
        conn.commit()
        conn.execute("VACUUM")
        conn.execute("PRAGMA optimize")
    finally:
        conn.close()

    sqlite_size = sqlite_path.stat().st_size
    sqlite_sha256 = _sha256_file(sqlite_path)
    with sqlite_path.open("rb") as src_file, gzip.open(
        gzip_path, "wb", compresslevel=6
    ) as dst_file:
        for chunk in iter(lambda: src_file.read(4 * 1024 * 1024), b""):
            dst_file.write(chunk)
    gzip_size = gzip_path.stat().st_size
    gzip_sha256 = _sha256_file(gzip_path)

    resolved_download_url = (
        download_url
        or f"https://github.com/{DEFAULT_REPO}/releases/download/{DEFAULT_RELEASE_TAG}/{ASSET_NAME}"
    )
    manifest: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "dump_date": resolved_dump_date,
        "source_url": source_url,
        "built_at": built_at,
        "video_count": len(merged_videos),
        "asset_name": ASSET_NAME,
        "download_url": resolved_download_url,
        "gzip_size_bytes": gzip_size,
        "gzip_sha256": gzip_sha256,
        "sqlite_size_bytes": sqlite_size,
        "sqlite_sha256": sqlite_sha256,
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build compact R18.dev SQLite dataset.")
    parser.add_argument("--dump", required=True, help="Path to r18dotdev dump (.sql or .sql.gz)")
    parser.add_argument("--output-dir", required=True, help="Directory for output artifacts")
    parser.add_argument("--dump-date", default=None, help="Dump date YYYY-MM-DD")
    parser.add_argument("--source-url", default="", help="Upstream dump URL recorded in manifest")
    parser.add_argument("--download-url", default="", help="Published asset URL recorded in manifest")
    parser.add_argument("--min-videos", type=int, default=1, help="Minimum expected AV video count")
    args = parser.parse_args(argv)

    manifest = build_dataset(
        dump_path=Path(args.dump),
        output_dir=Path(args.output_dir),
        dump_date=args.dump_date,
        source_url=args.source_url,
        download_url=args.download_url,
        min_videos=args.min_videos,
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
