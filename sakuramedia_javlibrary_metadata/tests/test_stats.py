from __future__ import annotations

from sakuramedia_javlibrary_metadata.movie_page import MoviePageRef
from sakuramedia_javlibrary_metadata.stats import (
    JavLibraryStatsSource,
    calculate_heat,
)
from tests.fixtures import MOVIE_HTML

PAGE_URL = "https://www.f101w.com/cn/javtest001.html"


class FakeGateway:
    def __init__(self, html: str):
        self.html = html
        self.calls = 0

    def get_page(self, movie_number: str):
        self.calls += 1
        ref = MoviePageRef(
            page_id="javtest001",
            movie_number=movie_number,
            title="Sample Title",
            source_url=PAGE_URL,
        )
        return ref, self.html


def test_fetch_stats() -> None:
    source = JavLibraryStatsSource(gateway=FakeGateway(MOVIE_HTML))

    snapshot = source.fetch_stats("SSNI-888")

    assert snapshot is not None
    assert snapshot.values == {
        "score": 7.8,
        "want_watch_count": 1349,
        "watched_count": 892,
        "owned_count": 1262,
    }
    assert snapshot.heat == calculate_heat(
        want_watch_count=1349,
        watched_count=892,
        owned_count=1262,
    )
    assert snapshot.heat == 856


def test_fetch_stats_without_score() -> None:
    html = MOVIE_HTML.replace(
        '<span class="score">(7.80)</span>',
        "",
    )
    source = JavLibraryStatsSource(gateway=FakeGateway(html))

    snapshot = source.fetch_stats("SSNI-888")

    assert snapshot is not None
    assert "score" not in snapshot.values
    assert snapshot.values["want_watch_count"] == 1349


def test_fetch_stats_returns_none_without_data() -> None:
    source = JavLibraryStatsSource(gateway=FakeGateway("<html></html>"))

    assert source.fetch_stats("SSNI-888") is None


def test_heat_is_zero_without_counts() -> None:
    assert calculate_heat() == 0
