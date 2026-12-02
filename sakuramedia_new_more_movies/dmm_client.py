"""DMM / FANZA GraphQL 历史热门影片清单客户端。"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from src.plugins import parse_movie_number_from_text

DMM_GRAPHQL_URL = "https://api.video.dmm.co.jp/graphql"
DMM_PAGE_SIZE = 120
DMM_MAX_TOTAL_ITEMS = 10000
RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}

HISTORY_SEARCH_QUERY = (
    "query MoreMoviesDmmHistory($limit: Int!, $offset: Int!) {"
    " legacySearchPPV("
    "   limit: $limit,"
    "   offset: $offset,"
    "   sort: BOOKMARK_COUNT,"
    "   floor: AV,"
    "   filter: { contentType: TWO_DIMENSION }"
    " ) {"
    "   result {"
    "     contents {"
    "       id"
    "       bookmarkCount"
    "       review { average count }"
    "     }"
    "   }"
    " }"
    "}"
)


class DmmHistoryError(RuntimeError):
    """DMM GraphQL 请求或响应解析失败。"""

    def __init__(self, detail: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(detail)


@dataclass(frozen=True)
class DmmHistoryItem:
    """DMM 历史收藏榜单条解析结果。"""

    cid: str
    movie_number: str
    bookmark_count: int
    review_count: int
    score: float | None
    rank_order: int


@dataclass(frozen=True)
class DmmHistoryPage:
    """单页 DMM 收藏榜结果，raw_count 用于判断是否已翻到末尾。"""

    items: tuple[DmmHistoryItem, ...]
    raw_count: int
    unparsed_count: int


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(0, value)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _optional_score(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return score if 0.0 <= score <= 5.0 else None


def parse_dmm_history_page(
    payload: Any,
    *,
    offset: int,
) -> DmmHistoryPage:
    """解析 GraphQL 响应；直接用宿主番号解析器从 CID 提取番号，解不出的跳过。"""
    if not isinstance(payload, dict):
        raise DmmHistoryError("DMM 响应不是 JSON 对象")
    errors = payload.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        message = (
            str(first.get("message"))
            if isinstance(first, dict) and first.get("message")
            else str(first)
        )
        raise DmmHistoryError(f"DMM GraphQL 错误: {message}")

    data = payload.get("data")
    search = data.get("legacySearchPPV") if isinstance(data, dict) else None
    result = search.get("result") if isinstance(search, dict) else None
    contents = result.get("contents") if isinstance(result, dict) else None
    if not isinstance(contents, list):
        raise DmmHistoryError("DMM 响应缺少 result.contents")

    items: list[DmmHistoryItem] = []
    unparsed_count = 0
    for idx, entry in enumerate(contents):
        if not isinstance(entry, dict):
            unparsed_count += 1
            continue
        cid = str(entry.get("id") or "").strip()
        movie_number = parse_movie_number_from_text(cid) if cid else ""
        if not movie_number:
            unparsed_count += 1
            continue
        review = entry.get("review")
        review_dict = review if isinstance(review, dict) else {}
        items.append(
            DmmHistoryItem(
                cid=cid,
                movie_number=movie_number,
                bookmark_count=_non_negative_int(entry.get("bookmarkCount")),
                review_count=_non_negative_int(review_dict.get("count")),
                score=_optional_score(review_dict.get("average")),
                rank_order=offset + idx + 1,
            )
        )
    return DmmHistoryPage(
        items=tuple(items),
        raw_count=len(contents),
        unparsed_count=unparsed_count,
    )


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    raw = response.headers.get("retry-after")
    if raw:
        try:
            return min(60.0, max(1.0, float(raw)))
        except ValueError:
            pass
    return min(30.0, float(2**attempt))


class DmmHistoryClient:
    """匿名分页拉取 DMM 2D 有码 AV 历史收藏榜。"""

    def __init__(
        self,
        *,
        timeout_seconds: float,
        max_retries: int,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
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

    def fetch_page(
        self,
        *,
        offset: int,
        limit: int = DMM_PAGE_SIZE,
    ) -> DmmHistoryPage:
        if offset < 0 or offset > DMM_MAX_TOTAL_ITEMS:
            raise ValueError(
                f"offset must be between 0 and {DMM_MAX_TOTAL_ITEMS}: {offset}"
            )
        if limit < 1 or limit > DMM_PAGE_SIZE:
            raise ValueError(
                f"limit must be between 1 and {DMM_PAGE_SIZE}: {limit}"
            )

        body = {
            "query": HISTORY_SEARCH_QUERY,
            "variables": {"limit": limit, "offset": offset},
        }
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        last_detail = "请求失败"
        for attempt in range(self.max_retries + 1):
            try:
                response = self._http.post(
                    DMM_GRAPHQL_URL,
                    json=body,
                    headers=headers,
                )
            except httpx.RequestError as exc:
                last_detail = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    self._sleep(min(30.0, float(2**attempt)))
                    continue
                raise DmmHistoryError(last_detail) from exc

            if (
                response.status_code in RETRYABLE_STATUS_CODES
                and attempt < self.max_retries
            ):
                self._sleep(_retry_delay(response, attempt))
                continue
            if response.status_code >= 400:
                raise DmmHistoryError(
                    f"HTTP {response.status_code}",
                    status_code=response.status_code,
                )
            try:
                payload = response.json()
            except ValueError as exc:
                raise DmmHistoryError("DMM 响应不是合法 JSON") from exc
            return parse_dmm_history_page(payload, offset=offset)

        raise DmmHistoryError(last_detail)
