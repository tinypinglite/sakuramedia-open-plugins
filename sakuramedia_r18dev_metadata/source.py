"""基于本地 R18.dev 精简 SQLite 的只读影片元数据查询与封面/剧照下载。"""

from __future__ import annotations

import hashlib
import re
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from loguru import logger
from src.plugins import (
    PluginImageRef,
    PluginMetadataActor,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)

from .dataset import dataset_db_path

if TYPE_CHECKING:
    from .actor_sync import R18DevActorIndex

SITE_DETAIL_URL = "https://r18.dev/videos/vod/movies/detail/-/id={content_id}/"
DMM_IMAGE_BASE_URL = "https://pics.dmm.co.jp/"
_IMAGE_REFERER = "https://video.dmm.co.jp/"
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_MAX_GALLERY_IMAGES = 100
AUTO_LANGUAGE = "auto"
METADATA_LANGUAGES = ("zh-CN", "en", "ja")

_SPLIT_RIGHT_RE = re.compile(r"^([A-Z]*)0*(\d+)([A-Z]*)$")
_COMPACT_CODE_RE = re.compile(r"^(\d*[A-Z]+)0*(\d+)([A-Z]*)$")
_PLATFORM_PREFIX_RE = re.compile(r"^(\d{3})([A-Z]{2,10}-\d+[A-Z]*)$")
_DMM_IMAGE_HOSTS = (".dmm.co.jp", ".dmm.com")
_PLACEHOLDER_URL_MARKERS = ("now_printing", "/noimage/")
_PLACEHOLDER_IMAGE_MD5S = frozenset({"f591f3826a1085af5cdeeca250b2c97a"})
_COVER_SMALL_RE = re.compile(
    r"^(?P<stem>.+?)(?:ps|pt)\.(?P<suffix>jpe?g|png|webp|gif)$",
    re.I,
)
_SAMPLE_IMAGE_RE = re.compile(
    r"^(?P<stem>.+)-(?P<index>\d+)\.(?P<suffix>jpe?g|png|webp|gif)$",
    re.I,
)
# DMM 图床部分旧片剧照挂在 3 位 CID 路径（如 118abw041 / 118abp581），5 位补零路径会 302 到占位图。
_DMM_PADDED_PLOT_PATH = re.compile(
    r"^(?P<base>/digital/video/)(?P<prefix>[a-z0-9_]*?[a-z]+)00(?P<number>\d{3})"
    r"/(?P=prefix)00(?P=number)(?P<tail>jp-\d+\.(?:jpe?g|png|webp|gif))$",
    re.IGNORECASE,
)
_MAX_UNPADDED_PLOT_DIRS = 256
_IMAGE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
}


class Translator(Protocol):
    locale: str | None

    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class R18DevError(RuntimeError):
    """本地数据集异常或图片下载失败。"""


@dataclass(frozen=True)
class _VideoRow:
    content_id: str
    dvd_id: str | None
    dvd_key: str | None
    title_ja: str | None
    title_en: str | None
    release_date: str | None
    runtime_mins: int | None
    maker_id: int | None
    series_id: int | None
    jacket_path: str | None
    gallery_spec: str | None
    actress_ids: str | None
    director_ids: str | None
    category_ids: str | None


def canonical_dvd_key(value: str | None) -> str:
    """与数据集构建脚本一致的归一化番号键（例如 ``SSIS-001`` -> ``SSIS-1``）。"""
    cleaned = (value or "").strip().upper()
    if not cleaned:
        return ""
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
        return ""
    matched = _COMPACT_CODE_RE.fullmatch(compact)
    if matched:
        return f"{matched.group(1)}-{int(matched.group(2))}{matched.group(3)}"
    return compact


def lookup_dvd_keys(requested: str) -> tuple[str, ...]:
    """按精确键优先、剥离 3 位 MGS 平台前缀次之的顺序返回 ``dvd_key`` 候选。"""
    key = canonical_dvd_key(requested)
    if not key:
        return ()
    keys = [key]
    platform = _PLATFORM_PREFIX_RE.fullmatch(key)
    if platform and platform.group(2) not in keys:
        keys.append(platform.group(2))
    return tuple(keys)


def candidate_content_ids(requested: str) -> tuple[str, ...]:
    """为无 ``dvd_id`` 的 DMM 素人/数字片（如 ``simm729``）生成 ``content_id`` 候选。"""
    candidates: list[str] = []
    for key in lookup_dvd_keys(requested):
        if "-" not in key:
            low = key.lower()
            if low not in candidates:
                candidates.append(low)
            continue
        prefix, tail = key.split("-", 1)
        matched = _SPLIT_RIGHT_RE.fullmatch(tail)
        if matched is None:
            compact = f"{prefix}{tail}".lower()
            if compact not in candidates:
                candidates.append(compact)
            continue
        lead, digits, suffix = matched.groups()
        prefix_l = f"{prefix}{lead}".lower()
        suffix_l = suffix.lower()
        num = int(digits)
        variants = [
            f"{prefix_l}{num}{suffix_l}",
            f"{prefix_l}{num:03d}{suffix_l}",
            f"{prefix_l}{num:05d}{suffix_l}",
        ]
        if prefix == "3DSVR":
            variants.insert(0, f"13dsvr{num:05d}{suffix_l}")
        for variant in variants:
            if variant not in candidates:
                candidates.append(variant)
    return tuple(candidates)


def _is_dmm_image_host(hostname: str | None) -> bool:
    host = (hostname or "").lower()
    return any(host.endswith(suffix) for suffix in _DMM_IMAGE_HOSTS)


def large_cover_url(url: str) -> str:
    """将 DMM 竖版缩略封面（``*ps.jpg`` / ``*pt.jpg``）推测升级为高清完整封面（``*pl.jpg``）。"""
    parts = urlsplit(url)
    if not _is_dmm_image_host(parts.hostname):
        return url
    path = PurePosixPath(parts.path)
    matched = _COVER_SMALL_RE.match(path.name)
    if matched is None:
        return url
    name = f"{matched.group('stem')}pl.{matched.group('suffix')}"
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            str(path.with_name(name)),
            parts.query,
            parts.fragment,
        )
    )


def large_sample_url(url: str) -> str:
    """将 DMM 剧照缩略图（``*-1.jpg`` / ``*js-1.jpg``）推测升级为高清剧照（``*jp-1.jpg``）。"""
    parts = urlsplit(url)
    if not _is_dmm_image_host(parts.hostname):
        return url
    path = PurePosixPath(parts.path)
    matched = _SAMPLE_IMAGE_RE.match(path.name)
    if matched is None:
        return url
    stem = matched.group("stem")
    if stem.lower().endswith("jp"):
        return url
    if stem.lower().endswith("js"):
        stem = stem[:-2]
    name = f"{stem}jp-{matched.group('index')}.{matched.group('suffix')}"
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            str(path.with_name(name)),
            parts.query,
            parts.fragment,
        )
    )


def _rewrite_dmm_padded_plot_url(url: str) -> tuple[str, str] | None:
    """将 DMM 5 位补零剧照 URL 改写为去两位前导零的 3 位路径，并返回同片目录键。"""
    parts = urlsplit(url)
    normalized_path = re.sub(r"/{2,}", "/", parts.path)
    matched = _DMM_PADDED_PLOT_PATH.match(normalized_path)
    if matched is None:
        return None
    base = matched.group("base")
    prefix = matched.group("prefix")
    number = matched.group("number")
    tail = matched.group("tail")
    dir_key = f"{(parts.hostname or '').lower()}{base}{prefix}00{number}".lower()
    short_cid = f"{prefix}{number}"
    rewritten_path = f"{base}{short_cid}/{short_cid}{tail}"
    rewritten_url = urlunsplit(
        (parts.scheme, parts.netloc, rewritten_path, parts.query, parts.fragment)
    )
    return dir_key, rewritten_url


def _is_placeholder_image(response: httpx.Response) -> bool:
    lowered_path = response.url.path.lower()
    if any(marker in lowered_path for marker in _PLACEHOLDER_URL_MARKERS):
        return True
    return (
        bool(response.content)
        and hashlib.md5(response.content).hexdigest() in _PLACEHOLDER_IMAGE_MD5S
    )


def resolve_image_url(raw_path: str | None) -> str | None:
    """将 dump 中的相对图床路径补全为完整的 DMM HTTPS 图片 URL。"""
    text = (raw_path or "").strip()
    if not text:
        return None
    if text.startswith(("http://", "https://")):
        return text
    cleaned = text.lstrip("/")
    suffix = Path(urlsplit(cleaned).path).suffix.lower()
    if suffix not in _IMAGE_SUFFIXES:
        cleaned = f"{cleaned}.jpg"
    return urljoin(DMM_IMAGE_BASE_URL, cleaned)


def expand_gallery_urls(
    jacket_path: str | None,
    gallery_spec: str | None,
) -> tuple[str, ...]:
    """将精简库中的 ``gallery_spec`` 无损展开为高清剧照 URL 列表。"""
    spec = (gallery_spec or "").strip()
    if not spec:
        return ()
    if spec.startswith("!"):
        url = resolve_image_url(spec[1:])
        return (large_sample_url(url),) if url else ()

    parts = spec.split("|")
    if len(parts) != 3:
        return ()
    raw_prefix, first_str, last_str = parts
    if not (first_str.isdigit() and last_str.isdigit()):
        return ()

    start = int(first_str)
    end = int(last_str)
    if start > end or end - start + 1 > _MAX_GALLERY_IMAGES:
        return ()

    if raw_prefix.startswith("="):
        if not jacket_path or "/" not in jacket_path:
            return ()
        jacket_dir = jacket_path.rsplit("/", 1)[0] + "/"
        prefix = jacket_dir + raw_prefix[1:]
    else:
        prefix = raw_prefix

    width = len(first_str) if first_str.startswith("0") and len(first_str) > 1 else 0
    urls: list[str] = []
    for index in range(start, end + 1):
        num_token = f"{index:0{width}d}" if width else str(index)
        url = resolve_image_url(f"{prefix}{num_token}")
        if url:
            urls.append(large_sample_url(url))
    return tuple(urls)


def _parse_release_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _parse_id_list(raw: str | None) -> list[int]:
    if not raw:
        return []
    result: list[int] = []
    for token in raw.split(","):
        cleaned = token.strip()
        if cleaned.isdigit():
            result.append(int(cleaned))
    return result


def _suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


def _pick_localized(
    primary: str | None,
    fallback: str | None,
    *,
    prefer_english: bool,
) -> str | None:
    first, second = (fallback, primary) if prefer_english else (primary, fallback)
    for value in (first, second):
        if value and value.strip():
            return value.strip()
    return None


def _video_row_rank(
    row: _VideoRow,
    *,
    prefer_english: bool,
    preferred_cids: tuple[str, ...],
) -> tuple[int, int, int, int, str]:
    title_ok = 0 if (row.title_en if prefer_english else row.title_ja) else 1
    complete_ok = (
        0
        if (
            (row.title_ja or row.title_en)
            and row.release_date
            and row.runtime_mins
            and row.runtime_mins > 0
            and row.jacket_path
        )
        else 1
    )
    cid_pos = (
        preferred_cids.index(row.content_id)
        if row.content_id in preferred_cids
        else len(preferred_cids)
    )
    gallery_ok = 0 if row.gallery_spec else 1
    return (complete_ok, title_ok, cid_pos, gallery_ok, row.content_id)


class R18DevMetadataSource:
    """按番号从本地精简 SQLite 读取影片元数据，封面与剧照按需从 DMM 图床下载。"""

    def __init__(
        self,
        *,
        data_dir: Path,
        timeout_seconds: float,
        i18n: Translator,
        language: str = AUTO_LANGUAGE,
        actor_index: R18DevActorIndex | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.i18n = i18n
        self.language = language
        self.actor_index = actor_index
        self.client = client or httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=True,
        )
        self._logged_missing_db = False
        self._unpadded_plot_dirs_lock = threading.Lock()
        self._unpadded_plot_dirs: dict[str, None] = {}

    def _prefer_unpadded_plot(self, dir_key: str) -> bool:
        with self._unpadded_plot_dirs_lock:
            return dir_key in self._unpadded_plot_dirs

    def _remember_unpadded_plot(self, dir_key: str) -> None:
        with self._unpadded_plot_dirs_lock:
            if dir_key in self._unpadded_plot_dirs:
                return
            if len(self._unpadded_plot_dirs) >= _MAX_UNPADDED_PLOT_DIRS:
                self._unpadded_plot_dirs.pop(next(iter(self._unpadded_plot_dirs)))
            self._unpadded_plot_dirs[dir_key] = None

    def _resolved_language(self) -> str:
        if self.language in METADATA_LANGUAGES:
            return self.language
        locale = getattr(self.i18n, "locale", None)
        return locale if locale in METADATA_LANGUAGES else "zh-CN"

    def _open_db(self) -> sqlite3.Connection | None:
        db_path = dataset_db_path(self.data_dir)
        if not db_path.is_file():
            if not self._logged_missing_db:
                logger.info(
                    "R18.dev 本地数据集尚未同步，跳过查询 path={}", db_path
                )
                self._logged_missing_db = True
            return None
        self._logged_missing_db = False
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)

    def _lookup_video(
        self,
        conn: sqlite3.Connection,
        requested: str,
        *,
        prefer_english: bool,
    ) -> _VideoRow | None:
        dvd_keys = lookup_dvd_keys(requested)
        cids = candidate_content_ids(requested)
        select_sql = (
            "SELECT content_id, dvd_id, dvd_key, title_ja, title_en, "
            "release_date, runtime_mins, maker_id, series_id, "
            "jacket_path, gallery_spec, actress_ids, director_ids, category_ids "
            "FROM videos"
        )

        for key in dvd_keys:
            rows = [
                _VideoRow(*raw)
                for raw in conn.execute(
                    f"{select_sql} WHERE dvd_key = ?", (key,)
                ).fetchall()
            ]
            if rows:
                rows.sort(
                    key=lambda item: _video_row_rank(
                        item,
                        prefer_english=prefer_english,
                        preferred_cids=cids,
                    )
                )
                return rows[0]

        if not cids:
            return None
        placeholders = ",".join("?" for _ in cids)
        allowed_keys = set(dvd_keys)
        rows = [
            _VideoRow(*raw)
            for raw in conn.execute(
                f"{select_sql} WHERE content_id IN ({placeholders})",
                cids,
            ).fetchall()
            if raw[2] is None or raw[2] in allowed_keys
        ]
        if not rows and self.actor_index is not None and dvd_keys:
            # 2026-02 起上游无 dvd_id 的带渠道前缀新片（如 118abf406 / 1start00677）
            # 在派生索引就绪时通过推导番号反查 content_id，形成与演员同步的闭环。
            derived_cids = self.actor_index.lookup_derived_content_ids(dvd_keys)
            if derived_cids:
                d_placeholders = ",".join("?" for _ in derived_cids)
                rows = [
                    _VideoRow(*raw)
                    for raw in conn.execute(
                        f"{select_sql} WHERE content_id IN ({d_placeholders})",
                        derived_cids,
                    ).fetchall()
                    if raw[2] is None or raw[2] in allowed_keys
                ]
                cids = derived_cids
        if not rows:
            return None
        rows.sort(
            key=lambda item: _video_row_rank(
                item,
                prefer_english=prefer_english,
                preferred_cids=cids,
            )
        )
        return rows[0]

    @staticmethod
    def _lookup_named_row(
        conn: sqlite3.Connection,
        table: str,
        columns: tuple[str, str],
        item_id: int | None,
    ) -> tuple[str | None, str | None] | None:
        if item_id is None:
            return None
        row = conn.execute(
            f"SELECT {columns[0]}, {columns[1]} FROM {table} WHERE id = ?",
            (item_id,),
        ).fetchone()
        if row is None:
            return None
        return row[0], row[1]

    @staticmethod
    def _lookup_named_map(
        conn: sqlite3.Connection,
        table: str,
        columns: tuple[str, str],
        ids: list[int],
    ) -> dict[int, tuple[str | None, str | None]]:
        if not ids:
            return {}
        unique_ids = list(dict.fromkeys(ids))
        placeholders = ",".join("?" for _ in unique_ids)
        rows = conn.execute(
            f"SELECT id, {columns[0]}, {columns[1]} FROM {table} "
            f"WHERE id IN ({placeholders})",
            unique_ids,
        ).fetchall()
        return {int(row[0]): (row[1], row[2]) for row in rows}

    def fetch_metadata(
        self, movie_number: str
    ) -> PluginMovieMetadataDraft | None:
        requested = (movie_number or "").strip()
        if not requested:
            return None
        conn = self._open_db()
        if conn is None:
            return None

        prefer_english = self._resolved_language() == "en"
        try:
            video = self._lookup_video(
                conn, requested, prefer_english=prefer_english
            )
            if video is None:
                return None

            title = _pick_localized(
                video.title_ja, video.title_en, prefer_english=prefer_english
            )
            release_date = _parse_release_date(video.release_date)
            duration_minutes = (
                video.runtime_mins
                if video.runtime_mins is not None and video.runtime_mins > 0
                else None
            )

            maker_pair = self._lookup_named_row(
                conn, "makers", ("name_ja", "name_en"), video.maker_id
            )
            maker_name = (
                _pick_localized(
                    maker_pair[0], maker_pair[1], prefer_english=prefer_english
                )
                if maker_pair
                else None
            )

            series_pair = self._lookup_named_row(
                conn, "series", ("name_ja", "name_en"), video.series_id
            )
            series_name = (
                _pick_localized(
                    series_pair[0],
                    series_pair[1],
                    prefer_english=prefer_english,
                )
                if series_pair
                else None
            )

            director_ids = _parse_id_list(video.director_ids)
            director_map = self._lookup_named_map(
                conn, "directors", ("name_kanji", "name_romaji"), director_ids
            )
            director_name: str | None = None
            for did in director_ids:
                pair = director_map.get(did)
                if pair is None:
                    continue
                director_name = _pick_localized(
                    pair[0], pair[1], prefer_english=prefer_english
                )
                if director_name:
                    break

            actress_ids = _parse_id_list(video.actress_ids)
            actress_map = self._lookup_named_map(
                conn, "actresses", ("name_kanji", "name_romaji"), actress_ids
            )
            actors: list[PluginMetadataActor] = []
            seen_actors: set[str] = set()
            for aid in actress_ids:
                pair = actress_map.get(aid)
                if pair is None:
                    continue
                primary = _pick_localized(
                    pair[0], pair[1], prefer_english=prefer_english
                )
                if not primary or primary in seen_actors:
                    continue
                seen_actors.add(primary)
                secondary = _pick_localized(
                    pair[0], pair[1], prefer_english=not prefer_english
                )
                aliases = (
                    [secondary] if secondary and secondary != primary else []
                )
                actors.append(
                    PluginMetadataActor(
                        name=primary,
                        alias_names=aliases,
                        gender=1,
                    )
                )

            category_ids = _parse_id_list(video.category_ids)
            category_map = self._lookup_named_map(
                conn, "categories", ("name_ja", "name_en"), category_ids
            )
            tags: list[str] = []
            seen_tags: set[str] = set()
            for cat_id in category_ids:
                pair = category_map.get(cat_id)
                if pair is None:
                    continue
                tag = _pick_localized(
                    pair[0], pair[1], prefer_english=prefer_english
                )
                if tag and tag not in seen_tags:
                    seen_tags.add(tag)
                    tags.append(tag)
        except sqlite3.Error as exc:
            raise R18DevError(
                self.i18n.t(
                    "errors.dataset_corrupted",
                    default="Local R18.dev dataset file is corrupted or unreadable",
                )
            ) from exc
        finally:
            conn.close()

        cover_url = resolve_image_url(video.jacket_path)
        plot_urls = [
            url
            for url in expand_gallery_urls(video.jacket_path, video.gallery_spec)
            if url != cover_url
        ]
        if not cover_url and plot_urls:
            cover_url = plot_urls.pop(0)

        return PluginMovieMetadataDraft(
            movie_number=requested.upper(),
            title=title,
            release_date=release_date,
            duration_minutes=duration_minutes,
            cover_image=(
                PluginImageRef(url=cover_url, referer=_IMAGE_REFERER)
                if cover_url
                else None
            ),
            summary="",
            maker_name=maker_name,
            director_name=director_name,
            series_name=series_name,
            actors=actors,
            tags=tags,
            plot_images=[
                PluginImageRef(url=url, referer=_IMAGE_REFERER)
                for url in plot_urls
            ],
            source_url=SITE_DETAIL_URL.format(content_id=video.content_id),
            source_id=video.content_id,
        )

    def download_image(
        self, image_ref: PluginImageRef, target_path: Path
    ) -> Path:
        headers = {
            **_IMAGE_HEADERS,
            "Referer": image_ref.referer or _IMAGE_REFERER,
        }
        dir_key: str | None = None
        rewritten = _rewrite_dmm_padded_plot_url(image_ref.url)
        if rewritten is not None:
            dir_key, unpadded_url = rewritten
            candidates: tuple[tuple[str, bool], ...] = (
                ((unpadded_url, True), (image_ref.url, False))
                if self._prefer_unpadded_plot(dir_key)
                else ((image_ref.url, False), (unpadded_url, True))
            )
        else:
            upgraded_cover = large_cover_url(image_ref.url)
            candidates = (
                ((upgraded_cover, False), (image_ref.url, False))
                if upgraded_cover != image_ref.url
                else ((image_ref.url, False),)
            )

        target = Path(target_path)
        for index, (candidate_url, is_unpadded) in enumerate(candidates):
            has_next = index + 1 < len(candidates)
            try:
                response = self.client.get(candidate_url, headers=headers)
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                if has_next and exc.response.status_code == 404:
                    continue
                raise
            if _is_placeholder_image(response):
                if has_next:
                    continue
                raise R18DevError(f"placeholder image: {response.url}")
            if not response.content:
                raise R18DevError("empty image")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(response.content)
            if is_unpadded and dir_key is not None:
                self._remember_unpadded_plot(dir_key)
            return target
        raise R18DevError("placeholder image")

    def fetch_movie(self, movie_number: str) -> PluginMovieMetadata | None:
        draft = self.fetch_metadata(movie_number)
        if draft is None:
            return None
        if (
            not draft.title
            or draft.release_date is None
            or draft.duration_minutes is None
            or draft.cover_image is None
        ):
            raise R18DevError(
                self.i18n.t(
                    "errors.missing_required_fields",
                    default="R18.dev record is missing the title, release date, duration, or cover",
                )
            )

        request_dir = self.data_dir / "metadata-tmp" / uuid4().hex
        try:
            request_dir.mkdir(parents=True)
            cover_path = self.download_image(
                draft.cover_image,
                request_dir / f"cover{_suffix(draft.cover_image.url)}",
            )
            plot_paths: list[Path] = []
            for index, image_ref in enumerate(draft.plot_images, start=1):
                target = request_dir / f"plot-{index:02d}{_suffix(image_ref.url)}"
                try:
                    plot_paths.append(self.download_image(image_ref, target))
                except (httpx.HTTPError, OSError, R18DevError):
                    target.unlink(missing_ok=True)
            return PluginMovieMetadata(
                movie_number=draft.movie_number,
                title=draft.title,
                release_date=draft.release_date,
                duration_minutes=draft.duration_minutes,
                cover_image_path=str(cover_path),
                summary=draft.summary,
                maker_name=draft.maker_name,
                director_name=draft.director_name,
                series_name=draft.series_name,
                actors=list(draft.actors),
                tags=list(draft.tags),
                plot_image_paths=[str(path) for path in plot_paths],
                source_url=draft.source_url,
                source_id=draft.source_id,
            )
        except Exception:
            shutil.rmtree(request_dir, ignore_errors=True)
            raise
