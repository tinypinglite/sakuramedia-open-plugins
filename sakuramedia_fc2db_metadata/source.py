"""FC2DB work page metadata lookup."""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx
from bs4 import BeautifulSoup
from src.plugins import (
    PluginImageRef,
    PluginMetadataActor,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)

from .rate_limit import RateLimiter

BASE_URL = "https://fc2db.net"
WORK_PATH = "/work/{video_id}/"
_VIDEO_ID = re.compile(r"^FC2(?:[-_. ]?PPV)?[-_. ]?(\d{5,})$", re.I)
_WORK_URL_ID = re.compile(r"/work/(\d{5,})(?:/|$)")
_ACT_URL_ID = re.compile(r"/actress/(\d+)(?:/|$)")
_SELLER_URL_ID = re.compile(r"/seller/(\d+)(?:/|$)")
_ISO_DURATION = re.compile(r"^P(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)$", re.I)
_CLOCK_DURATION = re.compile(r"(?<!\d)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?!\d)")
_ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_TITLE_PREFIX = re.compile(
    r"^\s*\[?\s*FC2(?:[-_. ]?PPV)?[-_. ]?\d{5,}\s*\]?\s*",
    re.I,
)
_TITLE_SITE_SUFFIX = re.compile(r"\s*[–\-|]\s*FC2DB\s*$", re.I)
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
# Do not send `Accept: text/html`: FC2DB's Cloudflare Worker age gate only
# intercepts HTML-accepting browser requests with a Turnstile challenge.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.7",
}


class Translator(Protocol):
    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class Fc2DbError(RuntimeError):
    """The FC2DB response cannot be turned into usable metadata."""


@dataclass(frozen=True)
class ParsedMovie:
    movie_number: str
    video_id: str
    title: str
    release_date: date | None
    duration_minutes: int | None
    maker_name: str | None
    actors: tuple[str, ...]
    tags: tuple[str, ...]
    cover_url: str | None
    source_url: str


def video_id(value: str) -> str:
    matched = _VIDEO_ID.match((value or "").strip())
    return matched.group(1) if matched else ""


def runtime_minutes(value: object) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    iso = _ISO_DURATION.match(text)
    if iso:
        hours, minutes, seconds = (int(part or 0) for part in iso.groups())
        total_seconds = hours * 3600 + minutes * 60 + seconds
        return max(1, round(total_seconds / 60)) if total_seconds > 0 else None
    clock = _CLOCK_DURATION.search(text)
    if not clock:
        return None
    hours, minutes, seconds = (int(part or 0) for part in clock.groups())
    total_seconds = hours * 3600 + minutes * 60 + seconds
    return max(1, round(total_seconds / 60)) if total_seconds > 0 else None


def _clean_title(raw: str) -> str:
    cleaned = _TITLE_SITE_SUFFIX.sub("", raw or "").strip()
    cleaned = _TITLE_PREFIX.sub("", cleaned).strip()
    return cleaned


def _parse_date(value: object) -> date | None:
    matched = _ISO_DATE.search(str(value or ""))
    if not matched:
        return None
    try:
        return date.fromisoformat(matched.group(1))
    except ValueError:
        return None


def _suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


def _iter_json_ld(soup: BeautifulSoup) -> list[dict[str, Any]]:
    objects: list[dict[str, Any]] = []
    for script in soup.select('script[type="application/ld+json"]'):
        raw = script.string or script.get_text()
        if not raw or not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        queue = payload if isinstance(payload, list) else [payload]
        for item in queue:
            if not isinstance(item, dict):
                continue
            graph = item.get("@graph")
            if isinstance(graph, list):
                objects.extend(node for node in graph if isinstance(node, dict))
            else:
                objects.append(item)
    return objects


def _extract_ld_type(
    objects: list[dict[str, Any]], expected: str
) -> dict[str, Any] | None:
    for item in objects:
        item_type = item.get("@type")
        if item_type == expected or (
            isinstance(item_type, list) and expected in item_type
        ):
            return item
    return None


def _extract_names(value: object) -> tuple[str, ...]:
    items = value if isinstance(value, list) else [value]
    names: list[str] = []
    for item in items:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
        elif isinstance(item, str):
            name = item.strip()
        else:
            name = ""
        if name:
            names.append(name)
    return tuple(dict.fromkeys(names))


def _page_video_id(
    soup: BeautifulSoup, video_ld: dict[str, Any] | None
) -> str:
    if video_ld:
        for candidate in (video_ld.get("url"), video_ld.get("name")):
            text = str(candidate or "").strip()
            if (m := _WORK_URL_ID.search(text)) is not None:
                return m.group(1)
            if (vid := video_id(text)):
                return vid
    canonical = soup.select_one('link[rel="canonical"]')
    if canonical and canonical.get("href"):
        if (m := _WORK_URL_ID.search(str(canonical["href"]))) is not None:
            return m.group(1)
    h1 = soup.select_one("h1")
    if h1:
        matched = re.search(
            r"FC2(?:[-_. ]?PPV)?[-_. ]?(\d{5,})",
            h1.get_text(" ", strip=True),
            re.I,
        )
        if matched:
            return matched.group(1)
    return ""


def _label_value(main: BeautifulSoup, label: str) -> str:
    lines = [
        line.strip()
        for line in main.get_text("\n").splitlines()
        if line.strip()
    ]
    for index, line in enumerate(lines):
        if line == label and index + 1 < len(lines):
            return lines[index + 1]
    return ""


def parse_work(
    html_text: str, requested: str, i18n: Translator
) -> ParsedMovie | None:
    wanted = video_id(requested)
    if not wanted:
        return None
    soup = BeautifulSoup(html_text, "html.parser")
    ld_objects = _iter_json_ld(soup)
    video_ld = _extract_ld_type(ld_objects, "VideoObject")
    found_id = _page_video_id(soup, video_ld)
    if found_id != wanted:
        return None

    main = soup.select_one("main") or soup
    title = ""
    h1 = soup.select_one("h1")
    if h1:
        title = _clean_title(h1.get_text(" ", strip=True))
    if not title:
        breadcrumb = _extract_ld_type(ld_objects, "BreadcrumbList")
        elements = (breadcrumb or {}).get("itemListElement") or []
        if isinstance(elements, list) and elements and isinstance(elements[-1], dict):
            title = _clean_title(str(elements[-1].get("name") or ""))
    if not title:
        og_title = soup.select_one('meta[property="og:title"]')
        if og_title and og_title.get("content"):
            title = _clean_title(str(og_title["content"]))
    if not title:
        raise Fc2DbError(
            i18n.t(
                "errors.invalid_response",
                default="FC2DB returned data that could not be recognized",
            )
        )

    release = _parse_date((video_ld or {}).get("uploadDate"))
    if release is None:
        release = _parse_date(_label_value(main, "販売日"))

    duration = runtime_minutes((video_ld or {}).get("duration"))
    if duration is None:
        duration = runtime_minutes(_label_value(main, "収録時間"))

    cover: str | None = None
    thumb = (video_ld or {}).get("thumbnailUrl")
    if isinstance(thumb, list) and thumb:
        thumb = thumb[0]
    if isinstance(thumb, str) and thumb.strip():
        cover = urljoin(BASE_URL, thumb.strip())
    if cover is None:
        img = main.select_one("img.wp-post-image")
        if img:
            src = str(img.get("src") or img.get("data-src") or "").strip()
            if src:
                cover = urljoin(BASE_URL, src)

    publishers = _extract_names((video_ld or {}).get("publisher"))
    maker_name = publishers[0] if publishers else None
    if maker_name is None:
        for link in main.select("a[href*='/seller/']"):
            if _SELLER_URL_ID.search(str(link.get("href") or "")):
                candidate = link.get_text(" ", strip=True)
                if candidate:
                    maker_name = candidate
                    break

    actors = _extract_names((video_ld or {}).get("actor"))
    if not actors:
        found_actors = [
            name
            for link in main.select("a[href*='/actress/']")
            if _ACT_URL_ID.search(str(link.get("href") or ""))
            and (name := link.get_text(" ", strip=True))
        ]
        actors = tuple(dict.fromkeys(found_actors))

    tags = tuple(
        dict.fromkeys(
            name
            for link in main.select("a[href*='/work-tags/']")
            if (name := link.get_text(" ", strip=True))
        )
    )

    return ParsedMovie(
        movie_number=f"FC2-PPV-{wanted}",
        video_id=wanted,
        title=title,
        release_date=release,
        duration_minutes=duration,
        maker_name=maker_name,
        actors=actors,
        tags=tags,
        cover_url=cover,
        source_url=f"{BASE_URL}{WORK_PATH.format(video_id=wanted)}",
    )


def _verification_page(response: httpx.Response) -> bool:
    if response.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    if response.headers.get("x-agegate-pass") == "0":
        return True
    snippet = response.text[:4096]
    return (
        "/__verify_age__" in snippet
        or "<title>年齢確認</title>" in snippet
        or "Just a moment" in snippet
        or "Attention Required! | Cloudflare" in snippet
    )


class Fc2DbMetadataSource:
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

    def _request(
        self, method: str, url: str, *, rate_limit: bool = True, **kwargs: Any
    ) -> httpx.Response:
        if rate_limit and self.rate_limiter is not None:
            self.rate_limiter.wait()
        headers = {**_HEADERS, **kwargs.pop("headers", {})}
        response = self.client.request(
            method, url, headers=headers, follow_redirects=True, **kwargs
        )
        if _verification_page(response):
            raise Fc2DbError(
                self.i18n.t(
                    "errors.verification_required",
                    default="FC2DB triggered age or browser verification; this lookup was not performed",
                )
            )
        return response

    def fetch_metadata(
        self, movie_number: str
    ) -> PluginMovieMetadataDraft | None:
        wanted = video_id(movie_number)
        if not wanted:
            return None
        url = f"{BASE_URL}{WORK_PATH.format(video_id=wanted)}"
        response = self._request("GET", url)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        parsed = parse_work(response.text, f"FC2-PPV-{wanted}", self.i18n)
        if parsed is None:
            return None
        return PluginMovieMetadataDraft(
            movie_number=parsed.movie_number,
            title=parsed.title,
            release_date=parsed.release_date,
            duration_minutes=parsed.duration_minutes,
            cover_image=(
                PluginImageRef(url=parsed.cover_url, referer=parsed.source_url)
                if parsed.cover_url
                else None
            ),
            summary="",
            maker_name=parsed.maker_name,
            actors=[
                PluginMetadataActor(name=name, gender=1)
                for name in parsed.actors
            ],
            tags=list(parsed.tags),
            plot_images=[],
            source_url=parsed.source_url,
            source_id=parsed.video_id,
        )

    def download_image(
        self, image_ref: PluginImageRef, target_path: Path
    ) -> Path:
        headers = (
            {**_HEADERS, "Referer": image_ref.referer}
            if image_ref.referer
            else dict(_HEADERS)
        )
        response = self._request(
            "GET", image_ref.url, rate_limit=False, headers=headers
        )
        response.raise_for_status()
        if not response.content:
            raise Fc2DbError("empty image")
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
            raise Fc2DbError(
                self.i18n.t(
                    "errors.missing_required_fields",
                    default="The FC2DB page is missing the release date, duration, or cover",
                )
            )

        request_dir = self.data_dir / "metadata-tmp" / uuid4().hex
        try:
            request_dir.mkdir(parents=True)
            cover_path = self.download_image(
                draft.cover_image,
                request_dir / f"cover{_suffix(draft.cover_image.url)}",
            )
            return PluginMovieMetadata(
                movie_number=draft.movie_number,
                title=draft.title,
                release_date=draft.release_date,
                duration_minutes=draft.duration_minutes,
                cover_image_path=str(cover_path),
                summary=draft.summary,
                maker_name=draft.maker_name,
                actors=list(draft.actors),
                tags=list(draft.tags),
                source_url=draft.source_url,
                source_id=draft.source_id,
            )
        except Exception:
            shutil.rmtree(request_dir, ignore_errors=True)
            raise
