"""JavLibrary movie page and search result parsing."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from urllib.parse import urljoin

from bs4 import BeautifulSoup

_PAGE_ID_RE = re.compile(r"([A-Za-z0-9]+)\.html(?:[?#].*)?$")
_BD_MARKERS = ("ブルーレイ", "blu-ray", "blu ray")
_BD_WORD_RE = re.compile(r"\bBD\b", re.IGNORECASE)


def normalize_movie_number(value: str) -> str:
    """Compact uppercase form used for comparisons and cache keys."""
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def page_id_from_url(value: str | None) -> str | None:
    match = _PAGE_ID_RE.search(value or "")
    return match.group(1) if match else None


@dataclass(frozen=True)
class MoviePageRef:
    page_id: str
    movie_number: str
    title: str
    source_url: str


@dataclass(frozen=True)
class SearchCandidate:
    ref: MoviePageRef
    is_bluray: bool


@dataclass(frozen=True)
class ParsedMoviePage:
    ref: MoviePageRef
    title: str
    release_date: date | None
    duration_minutes: int | None
    maker_name: str | None
    director_name: str | None
    actors: tuple[str, ...]
    tags: tuple[str, ...]
    cover_url: str | None
    plot_urls: tuple[str, ...]
    score: float | None
    want_watch_count: int | None
    watched_count: int | None
    owned_count: int | None


def _text(node) -> str:
    if node is None:
        return ""
    return " ".join(node.get_text(" ", strip=True).split())


def _optional(value: str) -> str | None:
    cleaned = (value or "").strip()
    if not cleaned or set(cleaned) <= {"-"}:
        return None
    return cleaned


def _int_from_text(value: str) -> int | None:
    match = re.search(r"\d+", (value or "").replace(",", ""))
    return int(match.group()) if match else None


def _float_from_text(value: str) -> float | None:
    match = re.search(r"\d+(?:\.\d+)?", value or "")
    return float(match.group()) if match else None


def _clean_title(raw_title: str, movie_number: str) -> str:
    if not raw_title:
        return movie_number
    cleaned = re.sub(
        rf"^\s*{re.escape(movie_number)}\s*",
        "",
        raw_title,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned or raw_title


def parse_movie_page_ref(
    html: str,
    *,
    expected_number: str,
    page_url: str | None,
    base_url: str | None = None,
) -> MoviePageRef | None:
    """Return the page identity only when it matches ``expected_number``."""
    soup = BeautifulSoup(html, "html.parser")
    movie_number = _text(soup.select_one("#video_id .text")) or _text(
        soup.select_one("#video_id")
    )
    if not movie_number:
        return None
    if normalize_movie_number(movie_number) != normalize_movie_number(
        expected_number
    ):
        return None

    title_link = soup.select_one("#video_title h3 a")
    title = _text(title_link)
    page_id = page_id_from_url(page_url) or page_id_from_url(
        str(title_link.get("href") or "") if title_link is not None else ""
    )
    if not page_id:
        return None

    source_url = page_url
    if not source_url or not page_id_from_url(source_url):
        if base_url:
            source_url = f"{base_url.rstrip('/')}/{page_id}.html"
        else:
            source_url = f"/{page_id}.html"
    return MoviePageRef(
        page_id=page_id,
        movie_number=movie_number,
        title=title or movie_number,
        source_url=source_url,
    )


def parse_search_candidates(
    html: str,
    *,
    expected_number: str,
    base_url: str,
) -> list[SearchCandidate]:
    """Parse search results and return exact-number matches, non-BD first."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[SearchCandidate] = []
    for block in soup.select("div.video"):
        number = _text(block.select_one("div.id"))
        if normalize_movie_number(number) != normalize_movie_number(
            expected_number
        ):
            continue
        link = next(
            (
                anchor
                for anchor in block.select("a[href]")
                if page_id_from_url(str(anchor.get("href") or ""))
            ),
            None,
        )
        if link is None:
            continue
        href = str(link.get("href") or "")
        page_id = page_id_from_url(href)
        if not page_id:
            continue
        title = _text(block.select_one("div.title")) or _text(link)
        title = title or str(link.get("title") or "")
        is_bluray = any(
            marker in title.lower() for marker in _BD_MARKERS
        ) or bool(_BD_WORD_RE.search(title))
        candidates.append(
            SearchCandidate(
                ref=MoviePageRef(
                    page_id=page_id,
                    movie_number=number,
                    title=title or number,
                    source_url=urljoin(f"{base_url.rstrip('/')}/", href),
                ),
                is_bluray=is_bluray,
            )
        )
    candidates.sort(key=lambda candidate: candidate.is_bluray)
    return candidates


def parse_movie_page(html: str, *, ref: MoviePageRef) -> ParsedMoviePage | None:
    soup = BeautifulSoup(html, "html.parser")
    parsed_ref = parse_movie_page_ref(
        html,
        expected_number=ref.movie_number,
        page_url=ref.source_url,
        base_url=None,
    )
    if parsed_ref is None:
        return None

    raw_title = _text(soup.select_one("#video_title h3 a")) or ref.title
    title = _clean_title(raw_title, parsed_ref.movie_number)

    release_text = _text(soup.select_one("#video_date .text"))
    release_date = None
    if release_text:
        try:
            release_date = date.fromisoformat(release_text)
        except ValueError:
            release_date = None

    duration_text = _text(soup.select_one("#video_length .text"))
    if not duration_text:
        duration_text = _text(soup.select_one("#video_length"))
    duration_minutes = _int_from_text(duration_text)

    maker_name = _optional(_text(soup.select_one("#video_maker .maker a")))
    if maker_name is None:
        maker_name = _optional(_text(soup.select_one("#video_label .label a")))
    director_name = _optional(_text(soup.select_one("#video_director .text")))

    actors = tuple(
        dict.fromkeys(
            _text(node)
            for node in soup.select("#video_cast .cast a")
            if _text(node)
        )
    )
    tags = tuple(
        dict.fromkeys(
            _text(node)
            for node in soup.select("#video_genres .genre a")
            if _text(node)
        )
    )

    cover_node = soup.select_one("#video_jacket_img")
    cover_url = None
    if cover_node is not None:
        cover_url = str(
            cover_node.get("src") or cover_node.get("data-src") or ""
        ).strip() or None

    plot_urls = tuple(
        dict.fromkeys(
            str(node.get("href") or "").strip()
            for node in soup.select("div.previewthumbs a[href]")
            if str(node.get("href") or "").strip()
        )
    )
    if not plot_urls:
        plot_urls = tuple(
            dict.fromkeys(
                str(node.get("src") or "").strip()
                for node in soup.select("div.previewthumbs img[src]")
                if str(node.get("src") or "").strip()
            )
        )

    score = _float_from_text(_text(soup.select_one("#video_review .score")))
    if score is not None and not 0 <= score <= 10:
        score = None

    want_watch_count = _int_from_text(
        _text(soup.select_one("#subscribed a"))
    )
    watched_count = _int_from_text(_text(soup.select_one("#watched a")))
    owned_count = _int_from_text(_text(soup.select_one("#owned a")))

    return ParsedMoviePage(
        ref=parsed_ref,
        title=title,
        release_date=release_date,
        duration_minutes=duration_minutes,
        maker_name=maker_name,
        director_name=director_name,
        actors=actors,
        tags=tags,
        cover_url=cover_url,
        plot_urls=plot_urls,
        score=score,
        want_watch_count=want_watch_count,
        watched_count=watched_count,
        owned_count=owned_count,
    )
