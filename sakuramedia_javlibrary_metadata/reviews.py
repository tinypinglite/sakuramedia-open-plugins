"""JavLibrary scored reviews and unscored comments delivery."""

from __future__ import annotations

import html as html_lib
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from bs4 import BeautifulSoup
from loguru import logger
from src.plugins import PluginMovieReview

from .constants import REVIEW_CACHE_TTL_SECONDS
from .gateway import JavLibraryGateway

_JST = timezone(timedelta(hours=9))
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_QUOTE_BLOCK = re.compile(
    r"\[quote(?:=[^\]]*)?\].*?\[/quote\]",
    re.IGNORECASE | re.DOTALL,
)
_BBCODE_TAG = re.compile(
    r"\[/?(?:b|i|u|s|color|size|font|url|img|code|spoiler|quote|align|list|\*)"
    r"(?:=[^\]]*)?\]",
    re.IGNORECASE,
)
_HTML_TAG = re.compile(
    r"</?(?:br|p|div|span|a|b|i|u|strong|em|img)[^>]*>",
    re.IGNORECASE,
)
_BR_TAG = re.compile(r"<br\s*/?>", re.IGNORECASE)


@dataclass(frozen=True)
class ParsedReview:
    id: int
    score: int
    content: str
    created_at: datetime | None
    username: str
    like_count: int


@dataclass(frozen=True)
class ParsedComment:
    id: int
    content: str
    created_at: datetime | None
    username: str
    like_count: int


def _text(node) -> str:
    if node is None:
        return ""
    return " ".join(node.get_text(" ", strip=True).split())


def _int_from_node(node) -> int:
    value = _text(node).replace(",", "")
    match = re.search(r"\d+", value)
    return int(match.group()) if match else 0


def _parse_datetime(value: str) -> datetime | None:
    cleaned = (value or "").strip()
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, _DATE_FORMAT).replace(tzinfo=_JST)
    except ValueError:
        return None


def clean_content(value: str) -> str:
    """Strip JavLibrary BBCode/HTML noise while keeping the user text."""
    text = html_lib.unescape(value or "")
    text = _BR_TAG.sub("\n", text)
    for _ in range(2):
        text = _QUOTE_BLOCK.sub("", text)
    text = _BBCODE_TAG.sub("", text)
    text = _HTML_TAG.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _parse_score(node) -> int:
    if node is None:
        return 0
    title = str(node.get("title") or "").strip()
    if title.isdigit():
        return max(0, min(10, int(title)))
    classes = " ".join(node.get("class") or [])
    match = re.search(r"rating(\d+)", classes)
    return max(0, min(10, int(match.group(1)))) if match else 0


def parse_reviews(html: str) -> tuple[ParsedReview, ...]:
    soup = BeautifulSoup(html, "html.parser")
    reviews: list[ParsedReview] = []
    for table in soup.select("table.review"):
        match = re.fullmatch(r"review_(\d+)", str(table.get("id") or ""))
        if match is None:
            continue
        content_node = table.select_one("textarea.hidden")
        content = clean_content(
            content_node.get_text() if content_node is not None else ""
        )
        score = _parse_score(table.select_one("div[class^='rating']"))
        if score <= 0 and not content:
            continue
        reviews.append(
            ParsedReview(
                id=int(match.group(1)),
                score=score,
                content=content,
                created_at=_parse_datetime(_text(table.select_one("td.date"))),
                username=_text(table.select_one("div.userid a")),
                like_count=_int_from_node(table.select_one("span.scoreup")),
            )
        )
    return tuple(reviews)


def parse_comments(html: str) -> tuple[ParsedComment, ...]:
    soup = BeautifulSoup(html, "html.parser")
    comments: list[ParsedComment] = []
    for table in soup.select("table.comment"):
        match = re.fullmatch(r"comment_(\d+)", str(table.get("id") or ""))
        if match is None:
            continue
        content_node = table.select_one("textarea.hidden")
        content = clean_content(
            content_node.get_text() if content_node is not None else ""
        )
        if not content:
            continue
        comments.append(
            ParsedComment(
                id=int(match.group(1)),
                content=content,
                created_at=_parse_datetime(_text(table.select_one("td.date"))),
                username=_text(table.select_one("div.userid a")),
                like_count=_int_from_node(table.select_one("span.scoreup")),
            )
        )
    return tuple(comments)


def parse_comment_pages(html: str) -> int:
    soup = BeautifulSoup(html, "html.parser")
    pages = [1]
    for anchor in soup.select("div.page_selector a.page[href]"):
        match = re.search(r"[?&]page=(\d+)", str(anchor.get("href") or ""))
        if match is not None:
            pages.append(int(match.group(1)))
    return max(pages)


def _timestamp(review: ParsedReview) -> float:
    if review.created_at is None:
        return 0.0
    return review.created_at.timestamp()


def _hot_review_key(review: ParsedReview) -> tuple[int, float]:
    return (-review.like_count, -_timestamp(review))


def _recent_review_key(review: ParsedReview) -> tuple[float, int]:
    return (-_timestamp(review), -review.like_count)


class JavLibraryReviewSource:
    """Merge scored reviews and unscored comments into the host review list."""

    def __init__(self, *, gateway: JavLibraryGateway, i18n: Any = None):
        self.gateway = gateway
        self.i18n = i18n
        self._lock = threading.RLock()
        self._reviews_cache: dict[
            str, tuple[float, tuple[ParsedReview, ...]]
        ] = {}
        self._comment_pages_cache: dict[
            tuple[str, int], tuple[float, tuple[ParsedComment, ...]]
        ] = {}
        self._comment_total_cache: dict[str, tuple[float, int]] = {}

    def fetch_reviews(
        self,
        movie_number: str,
        page: int,
        page_size: int,
        sort: str,
    ) -> list[PluginMovieReview] | None:
        page = max(1, int(page or 1))
        page_size = max(1, int(page_size or 20))
        ref = self.gateway.resolve_page(movie_number)
        if ref is None:
            return None

        reviews: tuple[ParsedReview, ...] = ()
        try:
            reviews = self._reviews(ref.page_id)
        except Exception as exc:
            logger.warning(
                "JavLibrary reviews fetch failed page_id={} detail={}",
                ref.page_id,
                exc,
            )
        ordered = self._sort_reviews(reviews, sort)

        start = (page - 1) * page_size
        end = start + page_size
        merged: list[ParsedReview | ParsedComment] = []
        if start < len(ordered):
            merged.extend(ordered[start : min(end, len(ordered))])

        comment_offset = max(0, start - len(ordered))
        comment_limit = page_size - len(merged)
        if comment_limit > 0:
            try:
                merged.extend(
                    self._comments_slice(
                        ref.page_id,
                        offset=comment_offset,
                        limit=comment_limit,
                    )
                )
            except Exception as exc:
                logger.warning(
                    "JavLibrary comments fetch failed page_id={} detail={}",
                    ref.page_id,
                    exc,
                )

        return [self._to_plugin_review(item) for item in merged]

    @staticmethod
    def _sort_reviews(
        reviews: tuple[ParsedReview, ...], sort: str
    ) -> tuple[ParsedReview, ...]:
        mode = (sort or "").strip().lower()
        if mode == "hotly":
            return tuple(sorted(reviews, key=_hot_review_key))
        return tuple(sorted(reviews, key=_recent_review_key))

    def _reviews(self, page_id: str) -> tuple[ParsedReview, ...]:
        with self._lock:
            cached = self._reviews_cache.get(page_id)
            if cached is not None and self._fresh(cached[0]):
                return cached[1]
        html = self.gateway.client.fetch_reviews_html(page_id)
        reviews = parse_reviews(html) if html else ()
        with self._lock:
            self._reviews_cache[page_id] = (self._now(), reviews)
        return reviews

    def _comment_page(
        self, page_id: str, page: int
    ) -> tuple[ParsedComment, ...] | None:
        key = (page_id, page)
        with self._lock:
            cached = self._comment_pages_cache.get(key)
            if cached is not None and self._fresh(cached[0]):
                return cached[1]
        html = self.gateway.client.fetch_comments_html(page_id, page)
        if html is None:
            return None
        comments = parse_comments(html)
        total_pages = (
            parse_comment_pages(html) if page == 1 else None
        )
        with self._lock:
            self._comment_pages_cache[key] = (self._now(), comments)
            if total_pages is not None:
                self._comment_total_cache[page_id] = (
                    self._now(),
                    total_pages,
                )
        return comments

    def _comment_total_pages(self, page_id: str) -> int:
        with self._lock:
            cached = self._comment_total_cache.get(page_id)
            if cached is not None and self._fresh(cached[0]):
                return cached[1]
        self._comment_page(page_id, 1)
        with self._lock:
            cached = self._comment_total_cache.get(page_id)
        return cached[1] if cached is not None else 1

    def _comments_slice(
        self, page_id: str, *, offset: int, limit: int
    ) -> tuple[ParsedComment, ...]:
        if limit <= 0:
            return ()
        total = self._comment_total_pages(page_id)
        items: list[ParsedComment] = []
        page = total
        while page >= 1 and len(items) < offset + limit:
            comments = self._comment_page(page_id, page)
            if comments is None:
                break
            items.extend(reversed(comments))
            page -= 1
        return tuple(items[offset : offset + limit])

    @staticmethod
    def _to_plugin_review(
        item: ParsedReview | ParsedComment,
    ) -> PluginMovieReview:
        if isinstance(item, ParsedReview):
            return PluginMovieReview(
                id=item.id,
                score=item.score,
                content=item.content,
                created_at=item.created_at,
                username=item.username,
                like_count=item.like_count,
                watch_count=0,
            )
        return PluginMovieReview(
            id=-item.id,
            score=0,
            content=item.content,
            created_at=item.created_at,
            username=item.username,
            like_count=item.like_count,
            watch_count=0,
        )

    @staticmethod
    def _now() -> float:
        return time.monotonic()

    @staticmethod
    def _fresh(timestamp: float) -> bool:
        return time.monotonic() - timestamp <= REVIEW_CACHE_TTL_SECONDS
