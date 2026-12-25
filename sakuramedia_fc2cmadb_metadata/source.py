"""FC2CMADB Inertia metadata lookup."""

from __future__ import annotations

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
    PluginMetadataActor,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)

from .rate_limit import RateLimiter

BASE_URL = "https://fc2cmadb.com"
ARTICLE_PATH = "/articles/{video_id}"
COMPONENT = "Articles/Show"
STUDIO = "FC2-PPV"
_VIDEO_ID = re.compile(r"^FC2(?:[-_. ]?PPV)?[-_. ]?(\d{5,})$", re.I)
_RUNTIME = re.compile(r"(?<!\d)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?!\d)")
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


class Fc2CmadbError(RuntimeError):
    """The FC2CMADB page cannot be turned into usable metadata."""


@dataclass(frozen=True)
class ParsedMovie:
    movie_number: str
    video_id: str
    title: str
    release_date: date
    duration_minutes: int
    tags: tuple[str, ...]
    cover_url: str
    source_url: str


def video_id(value: str) -> str:
    matched = _VIDEO_ID.match((value or "").strip())
    return matched.group(1) if matched else ""


def runtime_minutes(value: object) -> int:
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
            if self.script_type == "application/json":
                self.items.append("".join(self.buffer))
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.buffer.append(data)


def inertia_page(html_text: str) -> dict:
    parser = _ScriptParser()
    parser.feed(html_text)
    parser.close()
    for raw in parser.items:
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("props"), dict):
            return data
    return {}


def partial_headers(html_text: str) -> dict[str, str]:
    page = inertia_page(html_text)
    version = str(page.get("version") or "").strip()
    if not version or str(page.get("component") or "").strip() != COMPONENT:
        return {}
    return {
        "X-Inertia": "true",
        "X-Inertia-Version": version,
        "X-Inertia-Partial-Component": COMPONENT,
        "X-Inertia-Partial-Data": "actresses",
        "Accept": "text/html, application/xhtml+xml",
    }


def parse_actresses(payload: object) -> tuple[str, ...]:
    if isinstance(payload, bytes):
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError:
            return ()
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return ()
    props = payload.get("props") if isinstance(payload, dict) else None
    listed = props.get("actresses") if isinstance(props, dict) else None
    if not isinstance(listed, list):
        return ()
    return tuple(
        dict.fromkeys(
            name
            for one in listed
            if isinstance(one, dict) and (name := str(one.get("name") or "").strip())
        )
    )


def _suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


def parse_article(
    html_text: str, requested: str, i18n: Translator
) -> ParsedMovie | None:
    wanted = video_id(requested)
    page = inertia_page(html_text)
    article = (page.get("props") or {}).get("article")
    if not isinstance(article, dict) or str(article.get("video_id") or "") != wanted:
        return None
    title = str(article.get("title") or "").strip()
    if not title:
        raise Fc2CmadbError(
            i18n.t(
                "errors.invalid_response",
                default="FC2CMADB returned invalid data",
            )
        )
    try:
        release = date.fromisoformat(str(article.get("release_date") or "")[:10])
    except ValueError:
        release = None
    duration = runtime_minutes(article.get("duration"))
    cover = storage_original(article.get("image_url"))
    if release is None or duration <= 0 or not cover:
        raise Fc2CmadbError(
            i18n.t(
                "errors.missing_required_fields",
                default="FC2CMADB page is missing required fields",
            )
        )
    tags = tuple(
        dict.fromkeys(
            str((tag or {}).get("name") or "").strip()
            for tag in article.get("tags") or []
            if str((tag or {}).get("name") or "").strip()
        )
    )
    return ParsedMovie(
        movie_number=f"FC2-PPV-{wanted}",
        video_id=wanted,
        title=title,
        release_date=release,
        duration_minutes=duration,
        tags=tags,
        cover_url=cover,
        source_url=f"{BASE_URL}{ARTICLE_PATH.format(video_id=wanted)}",
    )


def _verification_page(response: httpx.Response) -> bool:
    if response.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    text = response.text[:4096]
    return "Just a moment" in text or "Attention Required! | Cloudflare" in text


class Fc2CmadbMetadataSource:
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
            raise Fc2CmadbError(
                self.i18n.t(
                    "errors.verification_required",
                    default="FC2CMADB requires browser verification",
                )
            )
        return response

    def _actresses(self, url: str, html_text: str) -> tuple[str, ...]:
        headers = partial_headers(html_text)
        if not headers:
            return ()
        try:
            response = self._request("GET", url, headers=headers)
            response.raise_for_status()
            return parse_actresses(response.content)
        except (httpx.HTTPError, ValueError, Fc2CmadbError):
            return ()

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
        parsed = parse_article(response.text, f"FC2-PPV-{wanted}", self.i18n)
        if parsed is None:
            return None
        actors = self._actresses(url, response.text)
        return PluginMovieMetadataDraft(
            movie_number=parsed.movie_number,
            title=parsed.title,
            release_date=parsed.release_date,
            duration_minutes=parsed.duration_minutes,
            cover_image=PluginImageRef(
                url=parsed.cover_url,
                referer=parsed.source_url,
            ),
            summary="",
            maker_name=STUDIO,
            actors=[
                PluginMetadataActor(name=name, gender=1)
                for name in actors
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
            "GET",
            image_ref.url,
            rate_limit=False,
            headers=headers,
        )
        response.raise_for_status()
        if not response.content:
            raise Fc2CmadbError("empty image")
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
            raise Fc2CmadbError(
                self.i18n.t(
                    "errors.missing_required_fields",
                    default="FC2CMADB page is missing required fields",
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
