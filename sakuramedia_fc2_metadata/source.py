"""FC2 official product-page metadata lookup."""

from __future__ import annotations

import html
import json
import re
import shutil
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from src.plugins import (
    PluginImageRef,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)

from .rate_limit import RateLimiter

BASE_URL = "https://adult.contents.fc2.com"
DEFAULT_REFERER = f"{BASE_URL}/"
ARTICLE_PATH = "/article/{video_id}/"
STUDIO = "FC2-PPV"
_VIDEO_ID = re.compile(r"^FC2(?:[-_. ]?PPV)?[-_. ]?(\d{5,})$", re.I)
_RUNTIME = re.compile(r"(?<!\d)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?!\d)")
_SOLD_ON = re.compile(r"販売日\s*[:：]\s*(\d{4})/(\d{2})/(\d{2})")
_THUMBNAIL_WRAPPER = re.compile(
    r"^https?://contents-thumbnail\d*\.fc2\.com/w\d+/(storage[\w.-]+\.fc2\.com/.+)$",
    re.I,
)
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.7",
}


class Translator(Protocol):
    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class Fc2Error(RuntimeError):
    """The FC2 product page cannot be turned into usable metadata."""


@dataclass(frozen=True)
class ParsedMovie:
    movie_number: str
    video_id: str
    title: str
    summary: str
    release_date: date
    duration_minutes: int
    tags: tuple[str, ...]
    cover_url: str
    sample_urls: tuple[str, ...]
    source_url: str


def video_id(value: str) -> str:
    matched = _VIDEO_ID.match((value or "").strip())
    return matched.group(1) if matched else ""


def canonical_code(value: str) -> str:
    found = video_id(value)
    return f"FC2-PPV-{found}" if found else ""


def strip_code(title: str, wanted: str) -> str:
    return re.sub(
        rf"^\s*\[?\s*FC2[-_. ]?(?:PPV)?[-_. ]?{re.escape(wanted)}\s*\]?\s*[-—:：]?\s*",
        "",
        str(title or ""),
        flags=re.I,
    ).strip()


def runtime_minutes(value: str) -> int:
    matched = _RUNTIME.search(str(value or ""))
    if not matched:
        return 0
    hours, minutes, seconds = matched.groups()
    total = int(hours or 0) * 60 + int(minutes) + int(seconds) / 60
    return max(1, round(total)) if total > 0 else 0


def storage_original(url: object) -> str:
    address = str(url or "").strip()
    if not address:
        return ""
    matched = _THUMBNAIL_WRAPPER.match(address)
    return f"https://{matched.group(1)}" if matched else address


def _clean(value: object) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return " ".join(html.unescape(text).split())


class _ScriptParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_script = False
        self.script_type = ""
        self.buffer: list[str] = []
        self.items: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.in_script = True
            self.script_type = dict(attrs).get("type") or ""
            self.buffer = []

    def handle_endtag(self, tag):
        if tag == "script" and self.in_script:
            if self.script_type == "application/ld+json":
                self.items.append("".join(self.buffer))
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.buffer.append(data)


def _product(html_text: str) -> dict | None:
    parser = _ScriptParser()
    parser.feed(html_text)
    parser.close()
    for raw in parser.items:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "Product":
            return data
    return None


def _tag_area(html_text: str) -> str:
    matched = re.search(
        r"<(?:div|section)[^>]+class=[\"'][^\"']*items_article_TagArea[^\"']*[\"'][^>]*>(.*?)</(?:div|section)>",
        html_text,
        re.S | re.I,
    )
    return matched.group(1) if matched else ""


def _sample_urls(html_text: str) -> tuple[str, ...]:
    matched = re.search(
        r"<(?:ul|div)[^>]+class=[\"'][^\"']*items_article_SampleImagesArea[^\"']*[\"'][^>]*>(.*?)</(?:ul|div)>",
        html_text,
        re.S | re.I,
    )
    if not matched:
        return ()
    def absolute(url: str) -> str:
        return f"https:{url}" if url.startswith("//") else url

    return tuple(
        dict.fromkeys(
            storage_original(absolute(url))
            for url in re.findall(r"href=[\"']([^\"']+)[\"']", matched.group(1))
            if storage_original(absolute(url))
        )
    )


def _seller_name(html_text: str) -> str:
    matched = re.search(
        r"<a[^>]+href=[\"'][^\"']*/users/[^\"']*[\"'][^>]*>(.*?)</a>",
        html_text,
        re.S | re.I,
    )
    return _clean(matched.group(1)) if matched else ""


def _suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


def parse_product(
    html_text: str, requested: str, i18n: Translator
) -> ParsedMovie | None:
    product = _product(html_text)
    wanted = video_id(requested)
    if product is None or not wanted or str(product.get("sku") or "") != wanted:
        return None
    title = strip_code(str(product.get("name") or ""), wanted)
    if not title:
        raise Fc2Error(
            i18n.t("errors.invalid_response", default="FC2 returned invalid data")
        )
    sold = _SOLD_ON.search(_clean(html_text))
    if sold is None:
        raise Fc2Error(
            i18n.t(
                "errors.missing_required_fields",
                default="FC2 page is missing required fields",
            )
        )
    info = re.search(
        r"<p[^>]+class=[\"'][^\"']*items_article_info[^\"']*[\"'][^>]*>(.*?)</p>",
        html_text,
        re.S | re.I,
    )
    duration = runtime_minutes(_clean(info.group(1)) if info else "")
    image = product.get("image")
    cover = storage_original(
        image.get("url") if isinstance(image, dict) else ""
    )
    if duration <= 0 or not cover:
        raise Fc2Error(
            i18n.t(
                "errors.missing_required_fields",
                default="FC2 page is missing required fields",
            )
        )
    tags = tuple(
        dict.fromkeys(
            name
            for raw in re.findall(r">([^<>]+)</a>", _tag_area(html_text))
            if (name := _clean(raw))
        )
    )
    return ParsedMovie(
        movie_number=f"FC2-PPV-{wanted}",
        video_id=wanted,
        title=title,
        summary=str(product.get("description") or "").strip(),
        release_date=date(
            int(sold.group(1)), int(sold.group(2)), int(sold.group(3))
        ),
        duration_minutes=duration,
        tags=tags,
        cover_url=cover,
        sample_urls=_sample_urls(html_text),
        source_url=f"{BASE_URL}{ARTICLE_PATH.format(video_id=wanted)}",
    )


def _verification_page(response: httpx.Response) -> bool:
    if response.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    text = response.text[:4096]
    return "Just a moment" in text or "Attention Required! | Cloudflare" in text


class Fc2MetadataSource:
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
        self, method: str, url: str, *, rate_limit: bool = True, **kwargs
    ) -> httpx.Response:
        if rate_limit and self.rate_limiter is not None:
            self.rate_limiter.wait()
        headers = {**_HEADERS, **kwargs.pop("headers", {})}
        response = self.client.request(
            method, url, headers=headers, follow_redirects=True, **kwargs
        )
        if _verification_page(response):
            raise Fc2Error(
                self.i18n.t(
                    "errors.verification_required",
                    default="FC2 requires browser verification",
                )
            )
        return response

    def fetch_metadata(
        self, movie_number: str
    ) -> PluginMovieMetadataDraft | None:
        wanted = video_id(movie_number)
        if not wanted:
            return None
        url = f"{BASE_URL}{ARTICLE_PATH.format(video_id=wanted)}"
        response = self._request("GET", url)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        parsed = parse_product(response.text, f"FC2-PPV-{wanted}", self.i18n)
        if parsed is None:
            return None
        return PluginMovieMetadataDraft(
            movie_number=parsed.movie_number,
            title=parsed.title,
            release_date=parsed.release_date,
            duration_minutes=parsed.duration_minutes,
            cover_image=PluginImageRef(
                url=parsed.cover_url,
                referer=parsed.source_url,
            ),
            summary=parsed.summary,
            maker_name=STUDIO,
            tags=list(parsed.tags),
            plot_images=[
                PluginImageRef(
                    url=sample_url,
                    referer=parsed.source_url,
                )
                for sample_url in parsed.sample_urls
            ],
            source_url=parsed.source_url,
            source_id=parsed.video_id,
        )

    def download_image(
        self, image_ref: PluginImageRef, target_path: Path
    ) -> Path:
        referer = image_ref.referer or DEFAULT_REFERER
        response = self._request(
            "GET",
            image_ref.url,
            rate_limit=False,
            headers={**_HEADERS, "Referer": referer},
        )
        response.raise_for_status()
        if not response.content:
            raise Fc2Error("empty image")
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
            raise Fc2Error(
                self.i18n.t(
                    "errors.missing_required_fields",
                    default="FC2 page is missing required fields",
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
                tags=list(draft.tags),
                plot_image_paths=[str(path) for path in plot_paths],
                source_url=draft.source_url,
                source_id=draft.source_id,
            )
        except Exception:
            shutil.rmtree(request_dir, ignore_errors=True)
            raise
