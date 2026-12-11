from __future__ import annotations

from datetime import date

from sakuramedia_javlibrary_metadata.movie_page import (
    MoviePageRef,
    parse_movie_page,
    parse_movie_page_ref,
    parse_search_candidates,
)
from tests.fixtures import MOVIE_HTML, SEARCH_HTML

BASE_URL = "https://www.f101w.com/cn"
MOVIE_URL = f"{BASE_URL}/javtest001.html"


def test_parse_movie_page() -> None:
    ref = parse_movie_page_ref(
        MOVIE_HTML,
        expected_number="SSNI-888",
        page_url=MOVIE_URL,
        base_url=BASE_URL,
    )
    assert ref is not None
    assert ref.page_id == "javtest001"

    parsed = parse_movie_page(MOVIE_HTML, ref=ref)
    assert parsed is not None
    assert parsed.ref.page_id == "javtest001"
    assert parsed.ref.movie_number == "SSNI-888"
    assert parsed.title == "Sample Title"
    assert parsed.release_date == date(2020, 10, 19)
    assert parsed.duration_minutes == 160
    assert parsed.maker_name == "Sample Maker"
    assert parsed.director_name == "Sample Director"
    assert parsed.actors == ("Actress A", "Actress B")
    assert parsed.tags == ("Tag A", "Tag B")
    assert parsed.cover_url is not None
    assert parsed.plot_urls == (
        "https://pics.dmm.co.jp/digital/video/ssni00888/ssni00888jp-1.jpg",
        "https://pics.dmm.co.jp/digital/video/ssni00888/ssni00888jp-2.jpg",
    )
    assert parsed.score == 7.8
    assert parsed.want_watch_count == 1349
    assert parsed.watched_count == 892
    assert parsed.owned_count == 1262


def test_parse_movie_page_ref_rejects_other_number() -> None:
    ref = parse_movie_page_ref(
        MOVIE_HTML,
        expected_number="SSNI-999",
        page_url=MOVIE_URL,
        base_url=BASE_URL,
    )
    assert ref is None


def test_parse_movie_page_missing_date() -> None:
    html = MOVIE_HTML.replace(
        '<td class="text">2020-10-19</td>',
        '<td class="text">----</td>',
    )
    ref = parse_movie_page_ref(
        html,
        expected_number="SSNI-888",
        page_url=MOVIE_URL,
        base_url=BASE_URL,
    )
    assert ref is not None
    parsed = parse_movie_page(html, ref=ref)
    assert parsed is not None
    assert parsed.release_date is None


def test_search_candidates_prefer_non_bluray() -> None:
    candidates = parse_search_candidates(
        SEARCH_HTML,
        expected_number="SSNI-888",
        base_url=BASE_URL,
    )

    assert [candidate.ref.page_id for candidate in candidates] == [
        "javtest001",
        "javtest002",
    ]
    assert candidates[0].is_bluray is False
    assert candidates[1].is_bluray is True


def test_search_candidates_require_exact_number() -> None:
    candidates = parse_search_candidates(
        SEARCH_HTML,
        expected_number="SSNI-889",
        base_url=BASE_URL,
    )
    assert candidates == []


def test_movie_ref_requires_page_id() -> None:
    html = MOVIE_HTML.replace(
        '<a href="/cn/javtest001.html">SSNI-888 Sample Title</a>',
        "<span>SSNI-888 Sample Title</span>",
    )
    ref = parse_movie_page_ref(
        html,
        expected_number="SSNI-888",
        page_url=None,
        base_url=BASE_URL,
    )
    assert ref is None


def test_movie_ref_uses_base_url_when_page_url_missing() -> None:
    html = MOVIE_HTML.replace(
        '<a href="/cn/javtest001.html">SSNI-888 Sample Title</a>',
        "<span>SSNI-888 Sample Title</span>",
    )
    ref = parse_movie_page_ref(
        html,
        expected_number="SSNI-888",
        page_url=None,
        base_url=BASE_URL,
    )
    assert ref is None

    ref_from_link = parse_movie_page_ref(
        MOVIE_HTML,
        expected_number="SSNI-888",
        page_url=None,
        base_url=BASE_URL,
    )
    assert ref_from_link is not None
    assert ref_from_link.source_url == "https://www.f101w.com/cn/javtest001.html"


def test_movie_page_rejects_number_mismatch() -> None:
    ref = MoviePageRef(
        page_id="javtest001",
        movie_number="SSNI-999",
        title="SSNI-999 Sample",
        source_url=MOVIE_URL,
    )
    assert parse_movie_page(MOVIE_HTML, ref=ref) is None
