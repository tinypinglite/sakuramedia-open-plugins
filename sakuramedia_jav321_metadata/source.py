"""JAV321 search and video page metadata lookup."""

from __future__ import annotations

import hashlib
import re
import shutil
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from bs4 import BeautifulSoup, Tag
from src.plugins import (
    PluginImageRef,
    PluginMetadataActor,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)

from .rate_limit import RateLimiter

BASE_URL = "https://jp.jav321.com"
SEARCH_PATH = "/search"
_VIDEO_SLUG = re.compile(r"/video/([^/?#]+)")
_PLATFORM_PREFIX = re.compile(r"^(\d{3})([A-Z]{2,10}\d+[A-Z]*)$")
_SPLIT_RIGHT = re.compile(r"^([A-Z]*)0*(\d+)([A-Z]*)$")
_COMPACT_CODE = re.compile(r"^(\d*[A-Z]+)0*(\d+)([A-Z]*)$")
_RUNTIME = re.compile(r"(\d+)\s*(?:minutes?|mins?|分)", re.I)
_ISO_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_ACTOR_SPLIT = re.compile(r"[\xa0\u3000]+|\s{2,}")
_COVER_BASENAME = re.compile(r"(?:pl\.(?:jpe?g|png|webp)$|^pb_)", re.I)
_HTTPS_HOSTS = frozenset(
    {"pics.dmm.co.jp", "image.jav321.com", "www.jav321.com", "jp.jav321.com"}
)
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_PLACEHOLDER_URL_MARKER = "now_printing"
_PLACEHOLDER_IMAGE_MD5S = frozenset({"f591f3826a1085af5cdeeca250b2c97a"})
# DMM 部分旧片剧照挂在 3 位 CID 路径（如 118abp581 / 118abp001），5 位补零路径会 302 到占位图。
_DMM_PADDED_PLOT_PATH = re.compile(
    r"^(?P<base>/digital/video/)(?P<prefix>[a-z0-9_]*?[a-z]+)00(?P<number>\d{3})"
    r"/(?P=prefix)00(?P=number)(?P<tail>jp-\d+\.(?:jpe?g|png|webp|gif))$",
    re.IGNORECASE,
)
_MAX_UNPADDED_PLOT_DIRS = 256
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.7",
}


class Translator(Protocol):
    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class Jav321Error(RuntimeError):
    """The JAV321 response cannot be turned into usable metadata."""


@dataclass(frozen=True)
class ParsedMovie:
    movie_number: str
    slug: str
    title: str
    summary: str
    release_date: date | None
    duration_minutes: int | None
    maker_name: str | None
    series_name: str | None
    actors: tuple[str, ...]
    tags: tuple[str, ...]
    cover_url: str | None
    plot_urls: tuple[str, ...]
    source_url: str


def _code_key(value: str) -> str:
    cleaned = (value or "").strip().upper()
    if not cleaned:
        return ""
    if "-" in cleaned or "_" in cleaned:
        parts = re.split(r"[-_]+", cleaned)
        if len(parts) >= 2:
            left = re.sub(r"[^A-Z0-9]", "", "".join(parts[:-1]))
            right = re.sub(r"[^A-Z0-9]", "", parts[-1])
            matched = _SPLIT_RIGHT.fullmatch(right)
            if left and matched:
                return f"{left}{matched.group(1)}{int(matched.group(2))}{matched.group(3)}"
    compact = re.sub(r"[^A-Z0-9]", "", cleaned)
    matched = _COMPACT_CODE.fullmatch(compact)
    if matched:
        return f"{matched.group(1)}{int(matched.group(2))}{matched.group(3)}"
    return compact


def codes_match(requested: str, page_code: str, slug: str = "") -> bool:
    req_key = _code_key(requested)
    page_key = _code_key(page_code)
    if not req_key or not page_key:
        return False
    if req_key == page_key:
        return True
    slug_key = _code_key(slug)
    # 3DSVR-1500 is stored under slug 13dsvr01500 with page code dsvr-1500.
    if req_key.startswith("3DSVR") and page_key == req_key[1:]:
        return req_key in slug_key
    # MGS platform numeric prefix (e.g. 300MIUM-1000 vs page code mium-1000).
    platform = _PLATFORM_PREFIX.fullmatch(req_key)
    if platform and page_key == platform.group(2):
        return not slug_key or req_key in slug_key
    return False


def normalize_image_url(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    resolved = urljoin(BASE_URL, text)
    parts = urlsplit(resolved)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme == "http" and host in _HTTPS_HOSTS:
        scheme = "https"
    path = re.sub(r"/{2,}", "/", parts.path)
    return urlunsplit((scheme, parts.netloc, path, parts.query, ""))


def _suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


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
    if _PLACEHOLDER_URL_MARKER in response.url.path.lower():
        return True
    return (
        bool(response.content)
        and hashlib.md5(response.content).hexdigest() in _PLACEHOLDER_IMAGE_MD5S
    )


def _parse_date(value: str) -> date | None:
    matched = _ISO_DATE.search(value or "")
    if not matched:
        return None
    try:
        return date.fromisoformat(matched.group(1))
    except ValueError:
        return None


def _parse_duration(value: str) -> int | None:
    matched = _RUNTIME.search(value or "")
    if not matched:
        return None
    minutes = int(matched.group(1))
    return minutes if minutes > 0 else None


def _parse_title(soup: BeautifulSoup) -> str:
    heading = soup.select_one(".panel-heading h3")
    if heading is None:
        return ""
    parts = [
        str(text)
        for text in heading.find_all(string=True)
        if text.find_parent("small") is None
    ]
    return " ".join("".join(parts).split())


def _extract_info_fields(col9: Tag) -> dict[str, tuple[str, list[str]]]:
    fields: dict[str, tuple[str, list[str]]] = {}
    for label_tag in col9.find_all("b"):
        label = label_tag.get_text(" ", strip=True)
        if not label:
            continue
        texts: list[str] = []
        links: list[str] = []
        for sibling in label_tag.next_siblings:
            if isinstance(sibling, Tag):
                if sibling.name in {"br", "b"}:
                    break
                if sibling.name == "a":
                    link_text = sibling.get_text(" ", strip=True)
                    if link_text:
                        links.append(link_text)
                else:
                    texts.append(sibling.get_text(" ", strip=True))
            else:
                texts.append(str(sibling))
        raw_value = "".join(texts).strip()
        if raw_value.startswith(":"):
            raw_value = raw_value[1:].strip()
        fields[label] = (raw_value, links)
    return fields


def _parse_actors(raw_text: str, links: list[str]) -> tuple[str, ...]:
    if links:
        return tuple(dict.fromkeys(name for name in links if name))
    cleaned = raw_text.strip()
    if not cleaned:
        return ()
    parts = [
        " ".join(chunk.split())
        for chunk in _ACTOR_SPLIT.split(cleaned)
        if chunk.strip()
    ]
    return tuple(dict.fromkeys(parts))


def _parse_summary(panel_body: Tag) -> str:
    rows = panel_body.find_all("div", class_="row", recursive=False)
    for row in rows[1:]:
        if row.find("video") is not None or row.find("img") is not None:
            continue
        if row.select_one("a[href*='/video/']") is not None:
            continue
        text = " ".join(row.get_text(" ", strip=True).split())
        if text:
            return text
    return ""


def _parse_images(
    soup: BeautifulSoup, panel_body: Tag
) -> tuple[str | None, tuple[str, ...]]:
    poster_url = ""
    video = panel_body.select_one("video#vjs_sample_player, video[poster]")
    if video and video.get("poster"):
        poster_url = normalize_image_url(str(video["poster"]))

    left_cover_url = ""
    first_row = panel_body.find("div", class_="row", recursive=False)
    if first_row is not None:
        left_img = first_row.select_one(".col-md-3 img")
        if left_img and left_img.get("src"):
            left_cover_url = normalize_image_url(str(left_img["src"]))

    right_imgs: list[str] = []
    for col in soup.select("div.col-md-3"):
        if col.find_parent(class_="panel-body") is not None:
            continue
        imgs = [
            normalize_image_url(str(img.get("src") or img.get("data-src") or ""))
            for img in col.select("img")
        ]
        imgs = [url for url in imgs if url]
        if imgs:
            right_imgs = list(dict.fromkeys(imgs))
            break

    cover_url: str | None = None
    plot_urls: list[str] = []
    if poster_url:
        cover_url = poster_url
        plot_urls = [url for url in right_imgs if url != cover_url]
    elif right_imgs and _COVER_BASENAME.search(Path(urlsplit(right_imgs[0]).path).name):
        cover_url = right_imgs[0]
        plot_urls = right_imgs[1:]
    else:
        cover_url = left_cover_url or (right_imgs[0] if right_imgs else None)
        plot_urls = [url for url in right_imgs if url != cover_url]

    return cover_url, tuple(dict.fromkeys(plot_urls))


def parse_video_page(
    html_text: str,
    requested: str,
    source_url: str,
    i18n: Translator,
) -> ParsedMovie | None:
    slug_match = _VIDEO_SLUG.search(source_url)
    if slug_match is None:
        return None
    slug = slug_match.group(1)

    soup = BeautifulSoup(html_text, "html.parser")
    panel_body = soup.select_one(".panel-body")
    col9 = panel_body.select_one(".col-md-9") if panel_body else None
    if panel_body is None or col9 is None:
        return None

    fields = _extract_info_fields(col9)
    page_code = fields.get("品番", ("", []))[0] or fields.get("Code", ("", []))[0]
    if not codes_match(requested, page_code, slug):
        return None

    title = _parse_title(soup)
    if not title:
        raise Jav321Error(
            i18n.t(
                "errors.invalid_response",
                default="JAV321 returned data that could not be recognized",
            )
        )

    actor_raw, actor_links = fields.get("出演者", ("", []))
    actors = _parse_actors(actor_raw, actor_links)

    maker_raw, maker_links = fields.get("メーカー", ("", []))
    maker_name = (maker_links[0] if maker_links else maker_raw) or None

    series_raw, series_links = fields.get("シリーズ", ("", []))
    series_name = (series_links[0] if series_links else series_raw) or None

    _, genre_links = fields.get("ジャンル", ("", []))
    tags = tuple(dict.fromkeys(tag for tag in genre_links if tag))

    date_raw = fields.get("配信開始日", ("", []))[0]
    release_date = _parse_date(date_raw)

    duration_raw = fields.get("収録時間", ("", []))[0]
    duration_minutes = _parse_duration(duration_raw)

    summary = _parse_summary(panel_body)
    cover_url, plot_urls = _parse_images(soup, panel_body)

    canonical_number = requested.strip().upper()
    return ParsedMovie(
        movie_number=canonical_number,
        slug=slug,
        title=title,
        summary=summary,
        release_date=release_date,
        duration_minutes=duration_minutes,
        maker_name=maker_name,
        series_name=series_name,
        actors=actors,
        tags=tags,
        cover_url=cover_url,
        plot_urls=plot_urls,
        source_url=source_url,
    )


class Jav321MetadataSource:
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

    def _request(
        self, method: str, url: str, *, rate_limit: bool = True, **kwargs: Any
    ) -> httpx.Response:
        if rate_limit and self.rate_limiter is not None:
            self.rate_limiter.wait()
        headers = {**_HEADERS, **kwargs.pop("headers", {})}
        return self.client.request(
            method, url, headers=headers, follow_redirects=True, **kwargs
        )

    def fetch_metadata(
        self, movie_number: str
    ) -> PluginMovieMetadataDraft | None:
        requested = (movie_number or "").strip()
        if not requested:
            return None
        response = self._request(
            "POST",
            f"{BASE_URL}{SEARCH_PATH}",
            data={"sn": requested},
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        final_url = str(response.url)
        if _VIDEO_SLUG.search(final_url) is None:
            return None

        parsed = parse_video_page(response.text, requested, final_url, self.i18n)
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
            summary=parsed.summary,
            maker_name=parsed.maker_name,
            series_name=parsed.series_name,
            actors=[
                PluginMetadataActor(name=name, gender=1)
                for name in parsed.actors
            ],
            tags=list(parsed.tags),
            plot_images=[
                PluginImageRef(url=url, referer=parsed.source_url)
                for url in parsed.plot_urls
            ],
            source_url=parsed.source_url,
            source_id=parsed.slug,
        )

    def download_image(
        self, image_ref: PluginImageRef, target_path: Path
    ) -> Path:
        return self._download_image(
            image_ref.url,
            Path(target_path),
            referer=image_ref.referer,
        )

    def _download_image(
        self, url: str, target: Path, *, referer: str | None = None
    ) -> Path:
        headers = (
            {**_HEADERS, "Referer": referer}
            if referer
            else dict(_HEADERS)
        )
        rewritten = _rewrite_dmm_padded_plot_url(url)
        if rewritten is None:
            dir_key: str | None = None
            candidates: tuple[tuple[str, bool], ...] = ((url, False),)
        else:
            dir_key, unpadded_url = rewritten
            candidates = (
                ((unpadded_url, True), (url, False))
                if self._prefer_unpadded_plot(dir_key)
                else ((url, False), (unpadded_url, True))
            )
        for index, (candidate_url, is_unpadded) in enumerate(candidates):
            has_next = index + 1 < len(candidates)
            try:
                response = self._request(
                    "GET", candidate_url, rate_limit=False, headers=headers
                )
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                if has_next and exc.response.status_code == 404:
                    continue
                raise
            if _is_placeholder_image(response):
                if has_next:
                    continue
                raise Jav321Error("placeholder image")
            if not response.content:
                raise Jav321Error("empty image")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(response.content)
            if is_unpadded and dir_key is not None:
                self._remember_unpadded_plot(dir_key)
            return target
        raise Jav321Error("placeholder image")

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
            raise Jav321Error(
                self.i18n.t(
                    "errors.missing_required_fields",
                    default="The JAV321 page is missing the release date, duration, or cover",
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
                except (httpx.HTTPError, OSError, Jav321Error):
                    target.unlink(missing_ok=True)
            return PluginMovieMetadata(
                movie_number=draft.movie_number,
                title=draft.title,
                release_date=draft.release_date,
                duration_minutes=draft.duration_minutes,
                cover_image_path=str(cover_path),
                summary=draft.summary,
                maker_name=draft.maker_name,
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
