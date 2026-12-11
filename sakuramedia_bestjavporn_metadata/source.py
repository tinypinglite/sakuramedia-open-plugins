"""BestJavPorn Japanese page search and metadata lookup."""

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
from bs4 import BeautifulSoup
from src.plugins import (
    PluginImageRef,
    PluginMetadataActor,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)

from .rate_limit import RateLimiter

BASE_URL = "https://www.bestjavporn.com"
SEARCH_PATH = "/ja/search/{query}/"
_VIDEO_SLUG = re.compile(r"/video/([^/?#]+)")
_FC2_ID = re.compile(r"^FC2(?:[-_. ]?PPV)?[-_. ]?(\d{5,})$", re.I)
_NUMERIC_CODE = re.compile(r"^(\d{6})([-_])(\d{2,3})$")
_SPLIT_TAIL = re.compile(r"^([A-Z]*)0*(\d+)([A-Z]*)$", re.I)
_ISO_DURATION = re.compile(
    r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$",
    re.I,
)
_MINUTES_TEXT = re.compile(r"(\d+)\s*(?:分|min)", re.I)
_DATE_TEXT = re.compile(r"\b(\d{4})[/-](\d{2})[/-](\d{2})\b")
_VARIANT_BRACKET = re.compile(
    r"^\s*\[(?:英語字幕|英文字幕|中国語字幕|中文字幕|無修正流出|無碼流出|"
    r"English Subbed|Chinese Subtitle|Uncensored Leaked|SUB Indo)\]\s*",
    re.I,
)
_STUDIO_CODE_PREFIX = re.compile(
    r"^\s*(?:(?:1Pondo|Caribbeancom(?:PR)?|Tokyo[- ]?Hot|10musume|Pacopacomama|"
    r"Muramura|Heyzo)\s+)?",
    re.I,
)
_UNDERSCORE_STUDIOS = ("1pondo", "10musume", "pacopacomama", "muramura")
_DECENSORED_TOKENS = ("無修正流出", "無碼流出", "uncensored leaked")
_SUBTITLE_TOKENS = (
    "英語字幕",
    "英文字幕",
    "中国語字幕",
    "中文字幕",
    "english subbed",
    "chinese subtitle",
    "sub indo",
)
_SUB_SLUG_C = re.compile(r"-\d+c(?:/|$)", re.I)
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}


class Translator(Protocol):
    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class BestJavPornError(RuntimeError):
    """The BestJavPorn response cannot be turned into usable metadata."""


@dataclass(frozen=True)
class ParsedMovie:
    movie_number: str
    slug: str
    title: str
    release_date: date | None
    duration_minutes: int | None
    maker_name: str | None
    actors: tuple[str, ...]
    tags: tuple[str, ...]
    cover_url: str | None
    source_url: str


def search_query(movie_number: str) -> str:
    cleaned = (movie_number or "").strip()
    if not cleaned:
        return ""
    fc2 = _FC2_ID.fullmatch(cleaned)
    if fc2:
        return f"FC2-PPV-{fc2.group(1)}"
    numeric = _NUMERIC_CODE.fullmatch(cleaned)
    if numeric and numeric.group(2) == "_":
        # Site search returns 404 for underscore numeric IDs, while hyphen
        # returns both Caribbeancom and 1Pondo results.
        return f"{numeric.group(1)}-{numeric.group(3)}"
    return cleaned


def canonical_movie_number(movie_number: str) -> str:
    cleaned = (movie_number or "").strip()
    fc2 = _FC2_ID.fullmatch(cleaned)
    if fc2:
        return f"FC2-PPV-{fc2.group(1)}"
    if _NUMERIC_CODE.fullmatch(cleaned):
        return cleaned
    return cleaned.upper()


def _code_regex(requested: str) -> re.Pattern[str]:
    cleaned = requested.strip().upper()
    if "-" in cleaned or "_" in cleaned:
        parts = re.split(r"[-_]+", cleaned)
        prefix = re.escape("-".join(parts[:-1]))
        tail = parts[-1]
        matched = _SPLIT_TAIL.fullmatch(tail)
        if matched:
            lead, digits, suffix = matched.groups()
            return re.compile(
                rf"(?<![A-Z0-9]){prefix}[-_ ]?{re.escape(lead)}0*{int(digits)}{re.escape(suffix)}(?![0-9A-Z])",
                re.I,
            )
    matched = re.fullmatch(r"([A-Z]+)0*(\d+)([A-Z]*)", cleaned)
    if matched:
        prefix, digits, suffix = matched.groups()
        return re.compile(
            rf"(?<![A-Z0-9]){re.escape(prefix)}[-_ ]?0*{int(digits)}{re.escape(suffix)}(?![0-9A-Z])",
            re.I,
        )
    return re.compile(rf"(?<![A-Z0-9]){re.escape(cleaned)}(?![0-9A-Z])", re.I)


def candidate_matches(requested: str, title: str, href: str) -> bool:
    cleaned = (requested or "").strip()
    if not cleaned:
        return False
    fc2 = _FC2_ID.fullmatch(cleaned)
    if fc2:
        vid = fc2.group(1)
        combined_lower = f"{title} {href}".lower()
        return "fc2" in combined_lower and bool(
            re.search(rf"(?<!\d){re.escape(vid)}(?!\d)", title or href)
        )

    numeric = _NUMERIC_CODE.fullmatch(cleaned)
    if numeric:
        left, sep, right = numeric.groups()
        combined_lower = f"{title} {href}".lower()
        if sep == "_":
            if "caribbeancom" in combined_lower:
                return False
            if re.search(rf"(?<!\d){left}_{right}(?!\d)", title):
                return True
            return bool(
                re.search(rf"(?<!\d){left}-{right}(?!\d)", href)
                and any(studio in combined_lower for studio in _UNDERSCORE_STUDIOS)
            )
        if re.search(rf"(?<!\d){left}_{right}(?!\d)", title):
            return False
        if any(studio in combined_lower for studio in _UNDERSCORE_STUDIOS):
            return False
        return bool(re.search(rf"(?<!\d){left}-{right}(?!\d)", title))

    pattern = _code_regex(cleaned)
    return bool(pattern.search(title))


def _candidate_rank(title: str, href: str) -> int:
    title_lower = title.lower()
    href_lower = href.lower()
    if "-decensored" in href_lower or any(
        token in title_lower for token in _DECENSORED_TOKENS
    ):
        return 2
    if (
        "-sub/" in href_lower
        or _SUB_SLUG_C.search(href_lower) is not None
        or any(token in title_lower for token in _SUBTITLE_TOKENS)
    ):
        return 1
    return 0


def select_candidate(html_text: str, requested: str) -> str | None:
    soup = BeautifulSoup(html_text, "html.parser")
    matches: list[tuple[int, int, str]] = []
    seen_urls: set[str] = set()
    for index, article in enumerate(soup.select("article")):
        link = article.select_one("a[href*='/video/']")
        if link is None:
            continue
        href = urljoin(BASE_URL, str(link.get("href") or "").strip())
        if not href or href in seen_urls:
            continue
        title = str(link.get("title") or "").strip() or link.get_text(" ", strip=True)
        if not candidate_matches(requested, title, href):
            continue
        seen_urls.add(href)
        matches.append((_candidate_rank(title, href), index, href))
    if not matches:
        return None
    matches.sort(key=lambda item: (item[0], item[1]))
    return matches[0][2]


def _parse_date(value: str) -> date | None:
    matched = _DATE_TEXT.search(value or "")
    if not matched:
        return None
    try:
        return date(
            int(matched.group(1)),
            int(matched.group(2)),
            int(matched.group(3)),
        )
    except ValueError:
        return None


def _parse_duration(iso_value: str, fallback_text: str) -> int | None:
    iso = _ISO_DURATION.fullmatch((iso_value or "").strip())
    if iso:
        days, hours, minutes, seconds = (int(part or 0) for part in iso.groups())
        total_seconds = days * 86400 + hours * 3600 + minutes * 60 + seconds
        if total_seconds > 0:
            return max(1, round(total_seconds / 60))
    matched = _MINUTES_TEXT.search(fallback_text or "")
    if matched:
        minutes = int(matched.group(1))
        return minutes if minutes > 0 else None
    return None


def _clean_title(raw: str, requested: str, entry_title: str) -> str:
    text = " ".join((raw or "").split())
    if not text:
        return ""
    stripped = text
    if entry_title and stripped.upper().startswith(entry_title.upper()):
        stripped = stripped[len(entry_title) :].strip()
    else:
        stripped = _STUDIO_CODE_PREFIX.sub("", stripped)
        fc2 = _FC2_ID.fullmatch(requested.strip())
        if fc2:
            stripped = re.sub(
                rf"^FC2(?:[-_. ]?PPV)?[-_. ]?{re.escape(fc2.group(1))}\s*",
                "",
                stripped,
                flags=re.I,
            )
        else:
            stripped = _code_regex(requested).sub("", stripped, count=1).strip()
    while True:
        updated = _VARIANT_BRACKET.sub("", stripped).strip()
        if updated == stripped:
            break
        stripped = updated
    return stripped or text


def _suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


def parse_detail(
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
    about = soup.select_one("#video-about")
    if about is None:
        return None

    entry_el = about.select_one("h4.entry-title")
    entry_title = entry_el.get_text(" ", strip=True) if entry_el else ""
    desc_el = about.select_one(".video-description p") or about.select_one(
        ".video-description"
    )
    raw_desc = desc_el.get_text(" ", strip=True) if desc_el else ""
    if not raw_desc:
        meta_desc = soup.select_one("meta[itemprop='description']")
        raw_desc = str(meta_desc.get("content") or "").strip() if meta_desc else ""
    if not raw_desc:
        h1 = soup.select_one("h1")
        raw_desc = h1.get_text(" ", strip=True) if h1 else ""

    verify_text = raw_desc or entry_title
    if not candidate_matches(requested, verify_text, source_url):
        return None

    title = _clean_title(raw_desc, requested, entry_title)
    if not title:
        raise BestJavPornError(
            i18n.t(
                "errors.invalid_response",
                default="BestJavPorn returned data that could not be recognized",
            )
        )

    date_el = about.select_one("#video-date")
    date_text = date_el.get_text(" ", strip=True) if date_el else ""
    release_date = _parse_date(date_text)
    if release_date is None:
        upload_meta = soup.select_one("meta[itemprop='uploadDate']")
        if upload_meta and upload_meta.get("content"):
            release_date = _parse_date(str(upload_meta["content"]))

    dur_meta = soup.select_one("meta[itemprop='duration']")
    dur_iso = str(dur_meta.get("content") or "") if dur_meta else ""
    duration_minutes = _parse_duration(dur_iso, date_text)

    cover_url: str | None = None
    for selector in ("meta[property='og:image']", "meta[itemprop='thumbnailUrl']"):
        meta = soup.select_one(selector)
        if meta and meta.get("content"):
            candidate = str(meta["content"]).strip()
            if candidate:
                cover_url = urljoin(BASE_URL, candidate)
                break

    studio_link = about.select_one("a[href*='/studio/']")
    maker_name = (
        studio_link.get_text(" ", strip=True) if studio_link else None
    ) or None

    actors = tuple(
        dict.fromkeys(
            name
            for link in about.select("a[href*='/pornstar/']")
            if (name := link.get_text(" ", strip=True))
        )
    )

    tags_list: list[str] = []
    seen_tags: set[str] = set()
    for link in about.select(".tags-list a[href*='/tag/']"):
        tag = link.get_text(" ", strip=True).lstrip("#").strip()
        key = tag.casefold()
        if not tag or key in seen_tags:
            continue
        seen_tags.add(key)
        tags_list.append(tag)

    return ParsedMovie(
        movie_number=canonical_movie_number(requested),
        slug=slug,
        title=title,
        release_date=release_date,
        duration_minutes=duration_minutes,
        maker_name=maker_name,
        actors=actors,
        tags=tuple(tags_list),
        cover_url=cover_url,
        source_url=source_url,
    )


def _verification_page(response: httpx.Response) -> bool:
    if response.headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    snippet = response.text[:4096]
    return "Just a moment" in snippet or "Attention Required! | Cloudflare" in snippet


class BestJavPornMetadataSource:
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

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        if self.rate_limiter is not None:
            self.rate_limiter.wait()
        headers = {**_HEADERS, **kwargs.pop("headers", {})}
        response = self.client.request(
            method, url, headers=headers, follow_redirects=True, **kwargs
        )
        if _verification_page(response):
            raise BestJavPornError(
                self.i18n.t(
                    "errors.verification_required",
                    default="BestJavPorn requires browser verification; this lookup was not performed",
                )
            )
        return response

    def fetch_metadata(
        self, movie_number: str
    ) -> PluginMovieMetadataDraft | None:
        requested = (movie_number or "").strip()
        query = search_query(requested)
        if not query:
            return None
        search_url = f"{BASE_URL}{SEARCH_PATH.format(query=quote(query, safe=''))}"
        search_resp = self._request("GET", search_url)
        # No-result pages return 404 while still rendering recommended video cards.
        if search_resp.status_code == 404:
            return None
        search_resp.raise_for_status()

        detail_url = select_candidate(search_resp.text, requested)
        if detail_url is None:
            return None

        detail_resp = self._request("GET", detail_url)
        if detail_resp.status_code == 404:
            return None
        detail_resp.raise_for_status()

        parsed = parse_detail(
            detail_resp.text, requested, str(detail_resp.url), self.i18n
        )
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
            source_id=parsed.slug,
        )

    def download_image(
        self, image_ref: PluginImageRef, target_path: Path
    ) -> Path:
        headers = (
            {**_HEADERS, "Referer": image_ref.referer}
            if image_ref.referer
            else dict(_HEADERS)
        )
        response = self._request("GET", image_ref.url, headers=headers)
        response.raise_for_status()
        if not response.content:
            raise BestJavPornError("empty image")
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
            raise BestJavPornError(
                self.i18n.t(
                    "errors.missing_required_fields",
                    default="The BestJavPorn page is missing the release date, duration, or cover",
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
