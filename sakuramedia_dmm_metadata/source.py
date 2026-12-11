"""DMM / FANZA GraphQL metadata lookup."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from src.plugins import (
    PluginImageRef,
    PluginMetadataActor,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)

from .rate_limit import RateLimiter

BASE_URL = "https://api.video.dmm.co.jp"
GRAPHQL_PATH = "/graphql"
CONTENT_PAGE = "https://video.dmm.co.jp/av/content/?id={cid}"
AMATEUR_CONTENT_PAGE = "https://video.dmm.co.jp/amateur/content/?id={cid}"
_IMAGE_REFERER = "https://video.dmm.co.jp/"
_IMAGE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
}
DETAIL_QUERY = (
    "query PeachContent($id: ID!) { ppvContent(id: $id) { id floor title description"
    " makerContentId makerReleasedAt deliveryStartDate duration maker { id name }"
    " label { id name } series { id name } actresses { id name } directors { id name }"
    " genres { id name } packageImage { largeUrl mediumUrl }"
    " sampleImages { imageUrl largeImageUrl } } }"
)
SEARCH_QUERY = (
    "query PeachSearch($limit: Int!, $sort: ContentSearchPPVSort!, $queryWord: String)"
    " { legacySearchPPV(limit: $limit, sort: $sort, queryWord: $queryWord)"
    " { result { contents { id } } } }"
)
SEARCH_LIMIT = 30
JST = timezone(timedelta(hours=9))
_CODE = re.compile(r"^(\d{3})?([A-Z]{2,8})-?(\d{1,5})([A-Z]{0,2})$")
_CID = re.compile(r"^(?:(?:[a-z]+_)?\d+)?([a-z]+)(\d{1,5})([a-z]*)$", re.I)
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_SAMPLE_IMAGE_NAME = re.compile(
    r"^(?P<stem>.+)-(?P<index>\d+)\.(?P<suffix>jpe?g|png|webp|gif)$",
    re.I,
)
_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
}


class Translator(Protocol):
    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class DmmError(RuntimeError):
    """A reachable DMM response could not be turned into usable metadata."""


@dataclass(frozen=True)
class ParsedMovie:
    movie_number: str
    cid: str
    title: str
    summary: str
    release_date: date
    duration_minutes: int
    maker_name: str | None
    director_name: str | None
    series_name: str | None
    actors: tuple[str, ...]
    tags: tuple[str, ...]
    cover_url: str
    sample_urls: tuple[str, ...]
    source_url: str


def normalise_code(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def canonical_code(value: str) -> str:
    parts = code_parts(value)
    if parts is None:
        return normalise_code(value)
    prefix, letters, number, suffix = parts
    return f"{prefix}{letters}{int(number)}{suffix}"


def code_parts(value: str) -> tuple[str, str, str, str] | None:
    matched = _CODE.match((value or "").strip().upper())
    if matched is None:
        return None
    return (
        matched.group(1) or "",
        matched.group(2),
        matched.group(3),
        matched.group(4) or "",
    )


def guessed_cids(value: str) -> list[str]:
    parts = code_parts(value)
    if parts is None:
        return []
    prefix, letters, number, suffix = parts
    num = int(number)
    return list(
        dict.fromkeys(
            (
                f"{prefix}{letters.lower()}{num:05d}{suffix.lower()}",
                f"{prefix}{letters.lower()}{num:03d}{suffix.lower()}",
            )
        )
    )


def guessed_cid(value: str) -> str:
    cids = guessed_cids(value)
    return cids[0] if cids else ""


def matching_cids(value: str, cids) -> list[str]:
    parts = code_parts(value)
    if parts is None:
        return []
    prefix, letters, number, suffix = parts
    found: list[tuple[bool, str]] = []
    for raw in cids:
        cid = str(raw or "").lower()
        matched = _CID.match(cid)
        if matched is None:
            continue
        found_letters, found_number, found_suffix = matched.groups()
        if found_letters != letters.lower():
            continue
        if int(found_number) != int(number):
            continue
        if suffix and found_suffix != suffix.lower():
            continue
        if prefix and not cid.startswith(prefix):
            continue
        found.append((bool(found_suffix), cid))
    return [cid for _, cid in sorted(found, key=lambda item: item[0])]


def parse_release_date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    if moment.tzinfo is None:
        return moment.date()
    return moment.astimezone(JST).date()


def parse_duration(value: object) -> int:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 0
    if seconds <= 0:
        return 0
    return max(1, round(seconds / 60))


def _name(row: object) -> str:
    if not isinstance(row, dict):
        return ""
    return str(row.get("name") or "").strip()


def _names(rows: object) -> tuple[str, ...]:
    if not isinstance(rows, list):
        return ()
    return tuple(
        name
        for row in rows
        if (name := _name(row))
    )


def _suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


def content_page_url(cid: str, floor: object = None) -> str:
    if str(floor or "").strip().upper() == "AMATEUR":
        return AMATEUR_CONTENT_PAGE.format(cid=cid)
    return CONTENT_PAGE.format(cid=cid)


def large_sample_url(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host.endswith(".dmm.co.jp"):
        return url
    path = PurePosixPath(parts.path)
    matched = _SAMPLE_IMAGE_NAME.match(path.name)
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


def _sample_url(row: object) -> str:
    if not isinstance(row, dict):
        return ""
    large_url = str(row.get("largeImageUrl") or "").strip()
    if large_url:
        return large_url
    image_url = str(row.get("imageUrl") or "").strip()
    return large_sample_url(image_url) if image_url else ""


def parse_item(item: dict, requested: str, i18n: Translator) -> ParsedMovie:
    cid = str(item.get("id") or "").strip()
    movie_number = str(item.get("makerContentId") or requested).strip()
    title = str(item.get("title") or "").strip()
    if not cid or not title:
        raise DmmError(
            i18n.t("errors.invalid_response", default="DMM / FANZA returned invalid data")
        )
    release = parse_release_date(item.get("makerReleasedAt")) or parse_release_date(
        item.get("deliveryStartDate")
    )
    duration = parse_duration(item.get("duration"))
    if release is None or duration <= 0:
        raise DmmError(
            i18n.t(
                "errors.missing_required_fields",
                default="DMM / FANZA data is missing required fields",
            )
        )
    package = item.get("packageImage") if isinstance(item.get("packageImage"), dict) else {}
    samples = tuple(
        url
        for row in item.get("sampleImages") or []
        if (url := _sample_url(row))
    )
    cover = str(package.get("largeUrl") or package.get("mediumUrl") or "").strip()
    if not cover and samples:
        cover = samples[0]
    if not cover:
        raise DmmError(
            i18n.t(
                "errors.missing_cover",
                default="DMM / FANZA data is missing the cover",
                movie_number=movie_number,
            )
        )
    actors = _names(item.get("actresses"))
    directors = _names(item.get("directors"))
    return ParsedMovie(
        movie_number=movie_number,
        cid=cid,
        title=title,
        summary=str(item.get("description") or "").strip(),
        release_date=release,
        duration_minutes=duration,
        maker_name=_name(item.get("maker")) or None,
        director_name=directors[0] if directors else None,
        series_name=_name(item.get("series")) or None,
        actors=actors,
        tags=_names(item.get("genres")),
        cover_url=cover,
        sample_urls=tuple(url for url in samples if url != cover),
        source_url=content_page_url(cid, item.get("floor")),
    )


class DmmMetadataSource:
    def __init__(
        self,
        *,
        data_dir: Path,
        timeout_seconds: float,
        i18n: Translator,
        rate_limiter: RateLimiter | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.i18n = i18n
        self.rate_limiter = rate_limiter
        self.client = client or httpx.Client(
            timeout=timeout_seconds, follow_redirects=True
        )

    def _graphql(self, query: str, variables: dict) -> dict:
        if self.rate_limiter is not None:
            self.rate_limiter.wait()
        response = self.client.post(
            f"{BASE_URL}{GRAPHQL_PATH}",
            headers=_HEADERS,
            json={"query": query, "variables": variables},
        )
        if response.status_code in {403, 429}:
            raise DmmError(
                self.i18n.t(
                    "errors.request_failed",
                    default="DMM / FANZA request failed",
                    status=response.status_code,
                )
            )
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError as error:
            raise DmmError(
                self.i18n.t(
                    "errors.invalid_response",
                    default="DMM / FANZA returned invalid data",
                )
            ) from error
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise DmmError(
                self.i18n.t(
                    "errors.invalid_response",
                    default="DMM / FANZA returned invalid data",
                )
            )
        return data

    def _content(self, cid: str) -> dict | None:
        item = self._graphql(DETAIL_QUERY, {"id": cid}).get("ppvContent")
        return item if isinstance(item, dict) and item.get("id") else None

    def _identified(self, requested: str, cid: str) -> dict | None:
        item = self._content(cid)
        if item is None:
            return None
        maker_code = str(item.get("makerContentId") or "").strip()
        if not maker_code or canonical_code(maker_code) != canonical_code(requested):
            return None
        return item

    def _search(self, requested: str) -> list[str]:
        parts = code_parts(requested)
        if parts is None:
            return []
        _, letters, number, suffix = parts
        data = self._graphql(
            SEARCH_QUERY,
            {
                "limit": SEARCH_LIMIT,
                "sort": "RELEASE_DATE",
                "queryWord": f"{letters} {number}{suffix}",
            },
        )
        result = (data.get("legacySearchPPV") or {}).get("result") or {}
        rows = result.get("contents") if isinstance(result, dict) else None
        return matching_cids(
            requested,
            (row.get("id") for row in rows or [] if isinstance(row, dict)),
        )

    def fetch_metadata(
        self, movie_number: str
    ) -> PluginMovieMetadataDraft | None:
        requested = (movie_number or "").strip()
        if not requested or code_parts(requested) is None:
            return None
        item: dict | None = None
        tried: set[str] = set()
        for cid in guessed_cids(requested):
            tried.add(cid)
            item = self._identified(requested, cid)
            if item is not None:
                break
        if item is None:
            for cid in self._search(requested):
                if cid in tried:
                    continue
                tried.add(cid)
                item = self._identified(requested, cid)
                if item is not None:
                    break
        if item is None:
            return None

        parsed = parse_item(item, requested, self.i18n)
        base_url = CONTENT_PAGE.format(cid="")
        return PluginMovieMetadataDraft(
            movie_number=parsed.movie_number,
            title=parsed.title,
            release_date=parsed.release_date,
            duration_minutes=parsed.duration_minutes,
            cover_image=PluginImageRef(
                url=urljoin(base_url, parsed.cover_url),
                referer=_IMAGE_REFERER,
            ),
            summary=parsed.summary,
            maker_name=parsed.maker_name,
            director_name=parsed.director_name,
            series_name=parsed.series_name,
            actors=[
                PluginMetadataActor(name=name, gender=1)
                for name in parsed.actors
            ],
            tags=list(parsed.tags),
            plot_images=[
                PluginImageRef(
                    url=urljoin(base_url, url),
                    referer=_IMAGE_REFERER,
                )
                for url in parsed.sample_urls
            ],
            source_url=parsed.source_url,
            source_id=parsed.cid,
        )

    def download_image(
        self, image_ref: PluginImageRef, target_path: Path
    ) -> Path:
        response = self.client.get(
            urljoin(CONTENT_PAGE.format(cid=""), image_ref.url),
            headers={
                **_IMAGE_HEADERS,
                "Referer": image_ref.referer or _IMAGE_REFERER,
            },
        )
        response.raise_for_status()
        if not response.content:
            raise DmmError("empty image")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(response.content)
        return target_path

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
            raise DmmError(
                self.i18n.t(
                    "errors.missing_required_fields",
                    default="DMM / FANZA data is missing required fields",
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
                except (httpx.HTTPError, OSError):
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
