"""MGStage product detail page metadata lookup."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urljoin, urlsplit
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

BASE_URL = "https://www.mgstage.com"
DETAIL_PATH = "/product/product_detail/{code}/"
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.7",
    "Cookie": "adc=1",
}
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_PLACEHOLDER_MARKER = "now_printing"
_COMPACT_CODE = re.compile(r"^(\d{0,3}[A-Z]{2,10})0*(\d+)([A-Z]*)$")
_HYPHENATED_CODE = re.compile(r"^(\d{0,3}[A-Z]{2,10})-(\d+)([A-Z]*)$")
_SPLIT_CODE = re.compile(r"^(\d{0,3}[A-Z]{2,10})(\d+)([A-Z]*)$")
_RUNTIME = re.compile(r"(\d+)\s*(?:min|minutes?|分)", re.I)
_DATE = re.compile(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})")


class Translator(Protocol):
    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class MgstageError(RuntimeError):
    """A reachable MGStage response could not be turned into usable metadata."""


@dataclass(frozen=True)
class ParsedMovie:
    movie_number: str
    title: str
    summary: str
    release_date: date | None
    duration_minutes: int | None
    maker_name: str | None
    series_name: str | None
    actors: tuple[str, ...]
    tags: tuple[str, ...]
    cover_url: str | None
    sample_urls: tuple[str, ...]
    source_url: str


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _code_key(value: str) -> str:
    cleaned = (value or "").strip().upper()
    if not cleaned:
        return ""
    matched = _HYPHENATED_CODE.fullmatch(cleaned)
    if matched is not None:
        return f"{matched.group(1)}{int(matched.group(2))}{matched.group(3)}"
    compact = re.sub(r"[^A-Z0-9]", "", cleaned)
    matched = _COMPACT_CODE.fullmatch(compact)
    if matched is not None:
        return f"{matched.group(1)}{int(matched.group(2))}{matched.group(3)}"
    return compact


def candidate_codes(value: str) -> list[str]:
    raw = (value or "").strip().upper()
    if not raw:
        return []
    candidates: list[str] = [raw]
    compact = re.sub(r"[^A-Z0-9]", "", raw)
    matched = _SPLIT_CODE.fullmatch(compact)
    if matched is not None:
        hyphenated = f"{matched.group(1)}-{matched.group(2)}{matched.group(3)}"
        if hyphenated not in candidates:
            candidates.append(hyphenated)
    return candidates


def _parse_date(value: str) -> date | None:
    matched = _DATE.search(value or "")
    if matched is None:
        return None
    try:
        return date(
            int(matched.group(1)),
            int(matched.group(2)),
            int(matched.group(3)),
        )
    except ValueError:
        return None


def _parse_duration(value: str) -> int | None:
    matched = _RUNTIME.search(value or "")
    if matched is None:
        return None
    minutes = int(matched.group(1))
    return minutes if minutes > 0 else None


def _suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


def _usable_image_url(raw_url: str | None, base_url: str) -> str | None:
    text = (raw_url or "").strip()
    if not text or _PLACEHOLDER_MARKER in text.lower():
        return None
    return urljoin(base_url, text)


def _cell_links(cell: Tag) -> tuple[str, ...]:
    seen: set[str] = set()
    items: list[str] = []
    for link in cell.select("a"):
        name = _clean_text(link.get_text(" ", strip=True))
        if name and name not in seen:
            seen.add(name)
            items.append(name)
    return tuple(items)


def _cell_scalar(cell: Tag) -> str | None:
    links = _cell_links(cell)
    if links:
        return links[0]
    text = _clean_text(cell.get_text(" ", strip=True))
    return text or None


def _parse_actors(cell: Tag) -> tuple[str, ...]:
    links = _cell_links(cell)
    if links:
        return links
    # 素人页通常为「りか 23歳 アパレル会社勤務」，无演员链接时不写入误导性名字。
    text = _clean_text(cell.get_text(" ", strip=True))
    if not text or re.search(r"[\d歳]", text) or " " in text:
        return ()
    return (text,)


def _detail_rows(soup: BeautifulSoup) -> dict[str, Tag]:
    rows: dict[str, Tag] = {}
    for tr in soup.select("div.detail_left table tr, table.detail_data tr"):
        th = tr.select_one("th")
        td = tr.select_one("td")
        if th is None or td is None:
            continue
        label = _clean_text(th.get_text(" ", strip=True)).rstrip(":：")
        if label and label not in rows:
            rows[label] = td
    return rows


def parse_detail_page(
    html: str,
    *,
    requested: str,
    source_url: str,
) -> ParsedMovie | None:
    """解析 MGStage 详情页；编号不匹配或缺少标题时返回 None。"""
    soup = BeautifulSoup(html, "html.parser")
    rows = _detail_rows(soup)
    page_code = (
        _clean_text(rows["品番"].get_text(" ", strip=True))
        if "品番" in rows
        else ""
    )
    if not page_code or _code_key(page_code) != _code_key(requested):
        return None

    title_el = soup.select_one("h1.tag")
    title = _clean_text(title_el.get_text(" ", strip=True)) if title_el else ""
    if not title:
        return None

    intro_el = soup.select_one("p.txt.introduction")
    summary = intro_el.get_text("\n", strip=True) if intro_el else ""

    release = None
    for key in ("配信開始日", "商品発売日"):
        if key in rows:
            release = _parse_date(rows[key].get_text(" ", strip=True))
            if release is not None:
                break

    duration = (
        _parse_duration(rows["収録時間"].get_text(" ", strip=True))
        if "収録時間" in rows
        else None
    )
    maker = _cell_scalar(rows["メーカー"]) if "メーカー" in rows else None
    series = _cell_scalar(rows["シリーズ"]) if "シリーズ" in rows else None
    actors = _parse_actors(rows["出演"]) if "出演" in rows else ()
    tags = _cell_links(rows["ジャンル"]) if "ジャンル" in rows else ()

    cover_el = soup.select_one("a#EnlargeImage")
    cover_url = _usable_image_url(
        cover_el.get("href") if cover_el else None,
        source_url,
    )
    if cover_url is None:
        fallback_img = soup.select_one("img.enlarge_image, div.detail_photo img")
        cover_url = _usable_image_url(
            fallback_img.get("src") if fallback_img else None,
            source_url,
        )

    samples: list[str] = []
    seen_urls: set[str] = {cover_url} if cover_url else set()
    for link in soup.select("a.sample_image"):
        sample_url = _usable_image_url(link.get("href"), source_url)
        if sample_url and sample_url not in seen_urls:
            seen_urls.add(sample_url)
            samples.append(sample_url)

    return ParsedMovie(
        movie_number=page_code,
        title=title,
        summary=summary,
        release_date=release,
        duration_minutes=duration,
        maker_name=maker,
        series_name=series,
        actors=actors,
        tags=tags,
        cover_url=cover_url,
        sample_urls=tuple(samples),
        source_url=source_url,
    )


class MgstageMetadataSource:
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
            timeout=timeout_seconds,
            follow_redirects=True,
        )

    def _fetch_detail_page(self, code: str) -> tuple[str, str] | None:
        if self.rate_limiter is not None:
            self.rate_limiter.wait()
        url = f"{BASE_URL}{DETAIL_PATH.format(code=quote(code, safe=''))}"
        response = self.client.get(url, headers=_HEADERS)
        if response.status_code == 404:
            return None
        if response.status_code in {403, 429}:
            raise MgstageError(
                self.i18n.t(
                    "errors.request_failed",
                    default="MGStage request failed with HTTP {status}",
                    status=response.status_code,
                )
            )
        response.raise_for_status()
        # 不存在的番号会被 302 重定向回首页。
        if "/product/product_detail/" not in response.url.path:
            return None
        return response.text, str(response.url)

    def fetch_metadata(
        self, movie_number: str
    ) -> PluginMovieMetadataDraft | None:
        requested = (movie_number or "").strip()
        if not requested:
            return None
        parsed: ParsedMovie | None = None
        for code in candidate_codes(requested):
            result = self._fetch_detail_page(code)
            if result is None:
                continue
            html, source_url = result
            parsed = parse_detail_page(
                html,
                requested=requested,
                source_url=source_url,
            )
            if parsed is not None:
                break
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
            director_name=None,
            series_name=parsed.series_name,
            actors=[
                PluginMetadataActor(name=name, gender=1)
                for name in parsed.actors
            ],
            tags=list(parsed.tags),
            plot_images=[
                PluginImageRef(url=url, referer=parsed.source_url)
                for url in parsed.sample_urls
            ],
            source_url=parsed.source_url,
            source_id=parsed.movie_number,
        )

    def download_image(
        self, image_ref: PluginImageRef, target_path: Path
    ) -> Path:
        response = self.client.get(
            image_ref.url,
            headers={
                **_HEADERS,
                "Referer": image_ref.referer or f"{BASE_URL}/",
            },
        )
        response.raise_for_status()
        content_type = (response.headers.get("content-type") or "").lower()
        if not response.content or "text/html" in content_type:
            raise MgstageError(
                self.i18n.t(
                    "errors.invalid_response",
                    default="MGStage returned invalid data",
                )
            )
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
            raise MgstageError(
                self.i18n.t(
                    "errors.missing_required_fields",
                    default="MGStage data is missing required fields",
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
                except (httpx.HTTPError, OSError, MgstageError):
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
