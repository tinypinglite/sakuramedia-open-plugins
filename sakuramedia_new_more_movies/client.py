"""JavDB Web 有码最新列表匿名客户端与解析器。"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from bs4 import BeautifulSoup

PAGE_SIZE = 40
RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}
CENSORED_LIST_PATH = "/censored"

_COUNT_PATTERN = re.compile(r"由\s*([0-9][0-9,.]*(?:[万萬])?)\s*人")
_SCORE_PATTERN = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*分(?!鍾|钟)")
_DATE_PATTERN = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_NUMERIC_COUNT_PATTERN = re.compile(r"([0-9]+(?:\.[0-9]+)?)([万萬])?")


class JavdbWebListError(RuntimeError):
    """JavDB Web 列表页抓取或解析失败。"""

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(detail)


@dataclass(frozen=True)
class CensoredMovieCard:
    """列表页单张有码影片卡片摘要。"""

    movie_number: str
    rating_count: int
    score: float | None
    release_date: str | None


@dataclass(frozen=True)
class CensoredListPage:
    """单页列表解析结果。"""

    items: tuple[CensoredMovieCard, ...]
    raw_count: int


def parse_count(raw_value: str | None) -> int:
    """解析评价人数文本，兼容千分位逗号和万/萬后缀。"""
    if raw_value is None:
        return 0
    cleaned = raw_value.strip().replace(",", "")
    match = _NUMERIC_COUNT_PATTERN.fullmatch(cleaned)
    if match is None:
        return 0
    number = float(match.group(1))
    if match.group(2):
        number *= 10000
    return max(0, int(number))


def _parse_score(text_value: str) -> float | None:
    match = _SCORE_PATTERN.search(text_value)
    if match is None:
        return None
    value = float(match.group(1))
    return value if 0.0 <= value <= 5.0 else None


def _parse_rating_count(text_value: str) -> int:
    match = _COUNT_PATTERN.search(text_value)
    if match is None:
        return 0
    return parse_count(match.group(1))


def _parse_release_date(text_value: str) -> str | None:
    match = _DATE_PATTERN.search(text_value)
    return match.group(1) if match is not None else None


def parse_censored_list_page(html: str) -> CensoredListPage:
    """解析 JavDB 有码列表页 HTML；结构异常时显式抛错而非返回空列表。"""
    soup = BeautifulSoup(html, "html.parser")
    movie_list = soup.select_one("div.movie-list")
    if movie_list is None:
        if soup.select_one("div.empty-message") is not None:
            return CensoredListPage(items=(), raw_count=0)
        raise JavdbWebListError("页面缺少 div.movie-list，可能触发验证或页面结构已变更")

    cards = movie_list.select("div.item")
    items: list[CensoredMovieCard] = []
    for card in cards:
        number_node = card.select_one("div.video-title strong")
        if number_node is None:
            continue
        movie_number = number_node.get_text(" ", strip=True)
        if not movie_number:
            continue

        score_node = card.select_one("div.score span.value")
        score_text = score_node.get_text(" ", strip=True) if score_node else ""
        meta_node = card.select_one("div.meta")
        meta_text = meta_node.get_text(" ", strip=True) if meta_node else ""

        items.append(
            CensoredMovieCard(
                movie_number=movie_number,
                rating_count=_parse_rating_count(score_text),
                score=_parse_score(score_text),
                release_date=_parse_release_date(meta_text),
            )
        )

    if cards and not items:
        raise JavdbWebListError("列表卡片中未能解析出任何番号，页面结构可能已变更")
    return CensoredListPage(items=tuple(items), raw_count=len(cards))


def _is_login_redirect(response: httpx.Response) -> bool:
    return response.url.path.rstrip("/") == "/login"


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    raw = response.headers.get("retry-after")
    if raw:
        try:
            return min(60.0, max(1.0, float(raw)))
        except ValueError:
            pass
    return min(30.0, float(2**attempt))


class JavdbCensoredListClient:
    """匿名抓取 JavDB 有码列表页（全部、按发布日期降序）。"""

    def __init__(
        self,
        *,
        host: str,
        timeout_seconds: float,
        max_retries: int,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.host = host
        self.max_retries = max_retries
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(
            timeout=httpx.Timeout(
                timeout_seconds,
                connect=min(10.0, timeout_seconds),
            ),
            follow_redirects=True,
        )
        self._sleep = sleep

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def build_page_url(self, page: int) -> str:
        if page < 1:
            raise ValueError(f"page must be >= 1: {page}")
        # vft=0 表示全部影片（不限磁链），vst=1 表示按发布日期降序。
        return f"https://{self.host}{CENSORED_LIST_PATH}?vft=0&vst=1&page={page}"

    def _headers(self) -> dict[str, str]:
        return {
            "user-agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/141.0 Safari/537.36"
            ),
            "accept-language": "zh-TW,zh;q=0.9,en;q=0.5",
            "referer": f"https://{self.host}{CENSORED_LIST_PATH}",
        }

    def fetch_page(self, page: int) -> CensoredListPage:
        url = self.build_page_url(page)
        last_detail = "请求失败"
        for attempt in range(self.max_retries + 1):
            try:
                response = self._http.get(url, headers=self._headers())
            except httpx.RequestError as exc:
                last_detail = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    self._sleep(min(30.0, float(2**attempt)))
                    continue
                raise JavdbWebListError(last_detail) from exc

            if (
                response.status_code in RETRYABLE_STATUS_CODES
                and attempt < self.max_retries
            ):
                self._sleep(_retry_delay(response, attempt))
                continue
            if response.status_code >= 400:
                raise JavdbWebListError(
                    f"HTTP {response.status_code}",
                    status_code=response.status_code,
                )
            if _is_login_redirect(response):
                raise JavdbWebListError("站点跳转到了登录页，匿名访问受限")
            return parse_censored_list_page(response.text)

        raise JavdbWebListError(last_detail)
