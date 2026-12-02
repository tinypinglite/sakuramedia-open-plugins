from __future__ import annotations

import httpx
import pytest

from sakuramedia_new_more_movies.client import (
    CensoredMovieCard,
    JavdbCensoredListClient,
    JavdbWebListError,
    parse_censored_list_page,
    parse_count,
)


def _list_html(cards_html: str) -> str:
    return f"""
    <html>
      <body>
        <div class="movie-list h cols-4 vcols-8">
          {cards_html}
        </div>
      </body>
    </html>
    """


def _card_html(
    number: str,
    score_text: str,
    release_date: str = "2026-12-02",
) -> str:
    return f"""
    <div class="item">
      <a class="box" href="/v/abc123">
        <div class="video-title"><strong>{number}</strong> Sample Title</div>
        <div class="score"><span class="value">{score_text}</span></div>
        <div class="meta">{release_date}</div>
      </a>
    </div>
    """


def test_parse_count_handles_commas_and_wan_suffix() -> None:
    assert parse_count("0") == 0
    assert parse_count("42") == 42
    assert parse_count("1,234") == 1234
    assert parse_count("1.5万") == 15000
    assert parse_count("2.3萬") == 23000
    assert parse_count(None) == 0
    assert parse_count("invalid") == 0


def test_parse_censored_list_page_extracts_cards() -> None:
    html = _list_html(
        "".join(
            [
                _card_html("START-675", "4.57分, 由1,234人評價", "2027-01-06"),
                _card_html("RD-1386", "0.0分, 由0人评价", "2027-01-21"),
                _card_html("SSNI-888", "4.2分, 由1.2萬人評價", "2026-12-01"),
            ]
        )
    )

    page = parse_censored_list_page(html)

    assert page.raw_count == 3
    assert page.items == (
        CensoredMovieCard("START-675", 1234, 4.57, "2027-01-06"),
        CensoredMovieCard("RD-1386", 0, 0.0, "2027-01-21"),
        CensoredMovieCard("SSNI-888", 12000, 4.2, "2026-12-01"),
    )


def test_parse_censored_list_page_handles_empty_message() -> None:
    html = '<html><body><div class="empty-message">暫無內容</div></body></html>'

    page = parse_censored_list_page(html)

    assert page.raw_count == 0
    assert page.items == ()


def test_parse_censored_list_page_rejects_unexpected_structure() -> None:
    with pytest.raises(JavdbWebListError, match="div.movie-list"):
        parse_censored_list_page("<html><body>Just a moment...</body></html>")


def test_client_builds_censored_release_desc_url() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            200,
            text=_list_html(_card_html("ABC-123", "4.5分, 由18人評價")),
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = JavdbCensoredListClient(
        host="javdb581.com",
        timeout_seconds=10.0,
        max_retries=1,
        http_client=http,
        sleep=lambda _s: None,
    )
    try:
        page = client.fetch_page(3)
    finally:
        client.close()
        http.close()

    assert seen_urls == ["https://javdb581.com/censored?vft=0&vst=1&page=3"]
    assert len(page.items) == 1
    assert page.items[0].movie_number == "ABC-123"
    assert page.items[0].rating_count == 18


def test_client_retries_on_429_and_succeeds() -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(
            200,
            text=_list_html(_card_html("ABC-123", "4.1分, 由9人評價")),
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = JavdbCensoredListClient(
        host="javdb581.com",
        timeout_seconds=10.0,
        max_retries=2,
        http_client=http,
        sleep=sleeps.append,
    )
    try:
        page = client.fetch_page(1)
    finally:
        client.close()
        http.close()

    assert attempts == 2
    assert sleeps == [2.0]
    assert page.items[0].movie_number == "ABC-123"


def test_client_raises_on_login_redirect() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login":
            return httpx.Response(200, text="<html><body>Login</body></html>")
        return httpx.Response(
            302,
            headers={"Location": "https://javdb581.com/login"},
        )

    http = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )
    client = JavdbCensoredListClient(
        host="javdb581.com",
        timeout_seconds=10.0,
        max_retries=0,
        http_client=http,
        sleep=lambda _s: None,
    )
    try:
        with pytest.raises(JavdbWebListError, match="登录"):
            client.fetch_page(1)
    finally:
        client.close()
        http.close()
