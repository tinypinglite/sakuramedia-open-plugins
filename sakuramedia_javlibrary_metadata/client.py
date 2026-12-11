"""HTTP client for the JavLibrary mirror."""

from __future__ import annotations

import time
from typing import Any

import httpx

from .movie_page import (
    MoviePageRef,
    parse_movie_page_ref,
    parse_search_candidates,
)
from .translations import runtime_text

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


class JavLibraryError(RuntimeError):
    """JavLibrary request or page structure error."""


class JavLibraryClient:
    """Read movie, review and comment pages from the configured mirror."""

    def __init__(
        self,
        *,
        host: str,
        timeout_seconds: float = 20,
        request_interval_seconds: float = 3.0,
        transport: httpx.BaseTransport | None = None,
        i18n: Any = None,
    ):
        self.host = host.strip().lower()
        self.base_url = f"https://{self.host}/cn"
        self.request_interval_seconds = max(0.0, request_interval_seconds)
        self.i18n = i18n
        self._last_request_at = 0.0
        self.client = httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=True,
            transport=transport,
            trust_env=transport is None,
            headers={
                "User-Agent": _USER_AGENT,
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": f"https://{self.host}/cn/",
            },
        )

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self):
        self.client.close()

    def _t(self, key: str, **params: Any) -> str:
        return runtime_text(self.i18n, key, **params)

    def _wait(self) -> None:
        delay = self.request_interval_seconds - (
            time.monotonic() - self._last_request_at
        )
        if delay > 0:
            time.sleep(delay)

    def _response(
        self,
        url_or_path: str,
        *,
        params: dict[str, str] | None = None,
        page_label: str,
        allow_not_found: bool = False,
    ) -> httpx.Response | None:
        url = url_or_path
        if not url.startswith(("http://", "https://")):
            url = f"{self.base_url}/{url.lstrip('/')}"
        self._wait()
        try:
            response = self.client.get(url, params=params)
        except httpx.HTTPError as exc:
            raise JavLibraryError(
                self._t("errors.http_request", page=page_label)
            ) from exc
        finally:
            self._last_request_at = time.monotonic()

        if (response.url.host or "").lower() != self.host:
            raise JavLibraryError(
                self._t("errors.unexpected_redirect", page=page_label)
            )
        if allow_not_found and response.status_code == 404:
            return None
        if response.status_code != 200:
            raise JavLibraryError(
                self._t(
                    "errors.http_status",
                    page=page_label,
                    status=response.status_code,
                )
            )
        return response

    def _html(
        self,
        url_or_path: str,
        *,
        params: dict[str, str] | None = None,
        page_label: str,
        allow_not_found: bool = False,
    ) -> tuple[str, str] | None:
        response = self._response(
            url_or_path,
            params=params,
            page_label=page_label,
            allow_not_found=allow_not_found,
        )
        if response is None:
            return None
        return response.text, str(response.url)

    def search_movie(
        self, movie_number: str
    ) -> tuple[MoviePageRef, str] | None:
        """Resolve a number to a movie page, handling search result lists."""
        search_label = self._t("errors.page.search")
        result = self._html(
            "vl_searchbyid.php",
            params={"keyword": movie_number},
            page_label=search_label,
        )
        if result is None:
            return None
        html, response_url = result

        ref = parse_movie_page_ref(
            html,
            expected_number=movie_number,
            page_url=response_url,
            base_url=self.base_url,
        )
        if ref is not None:
            return ref, html

        candidates = parse_search_candidates(
            html,
            expected_number=movie_number,
            base_url=self.base_url,
        )
        for candidate in candidates:
            detail = self._html(
                candidate.ref.source_url,
                page_label=self._t("errors.page.movie"),
            )
            if detail is None:
                continue
            detail_html, detail_url = detail
            ref = parse_movie_page_ref(
                detail_html,
                expected_number=movie_number,
                page_url=detail_url,
                base_url=self.base_url,
            )
            if ref is not None:
                return ref, detail_html
        return None

    def fetch_page_by_id(self, page_id: str) -> str | None:
        result = self._html(
            f"{page_id}.html",
            page_label=self._t("errors.page.movie"),
            allow_not_found=True,
        )
        return result[0] if result is not None else None

    def fetch_reviews_html(self, page_id: str) -> str | None:
        result = self._html(
            "videoreviews.php",
            params={"v": page_id},
            page_label=self._t("errors.page.reviews"),
            allow_not_found=True,
        )
        return result[0] if result is not None else None

    def fetch_comments_html(self, page_id: str, page: int) -> str | None:
        result = self._html(
            "videocomments.php",
            params={
                "v": page_id,
                "mode": "2",
                "page": str(max(1, page)),
            },
            page_label=self._t("errors.page.comments"),
            allow_not_found=True,
        )
        return result[0] if result is not None else None

    def fetch_image_bytes(self, url: str, *, referer: str | None = None) -> bytes:
        headers = {"Referer": referer} if referer else None
        try:
            response = self.client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise JavLibraryError(
                self._t("errors.image_request")
            ) from exc
        if response.status_code != 200:
            raise JavLibraryError(
                self._t("errors.image_status", status=response.status_code)
            )
        content = response.content
        if not content:
            raise JavLibraryError(self._t("errors.image_empty"))
        return content
