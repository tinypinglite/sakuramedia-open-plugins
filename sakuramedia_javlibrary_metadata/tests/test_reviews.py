from __future__ import annotations

from sakuramedia_javlibrary_metadata.movie_page import MoviePageRef
from sakuramedia_javlibrary_metadata.reviews import (
    JavLibraryReviewSource,
    parse_comment_pages,
    parse_comments,
    parse_reviews,
)
from tests.fixtures import (
    COMMENTS_PAGE_1,
    COMMENTS_PAGE_2,
    REVIEWS_HTML,
)

PAGE_URL = "https://www.f101w.com/cn/javtest001.html"


class FakeClient:
    def __init__(self):
        self.review_calls = 0
        self.comment_calls: list[int] = []

    def fetch_reviews_html(self, page_id: str) -> str:
        self.review_calls += 1
        return REVIEWS_HTML

    def fetch_comments_html(self, page_id: str, page: int) -> str | None:
        self.comment_calls.append(page)
        return {1: COMMENTS_PAGE_1, 2: COMMENTS_PAGE_2}.get(page)


class FakeGateway:
    def __init__(self):
        self.client = FakeClient()

    def _ref(self, movie_number: str) -> MoviePageRef:
        return MoviePageRef(
            page_id="javtest001",
            movie_number=movie_number,
            title="Sample Title",
            source_url=PAGE_URL,
        )

    def resolve_page(self, movie_number: str) -> MoviePageRef:
        return self._ref(movie_number)

    def get_page(self, movie_number: str):
        return self._ref(movie_number), "<html></html>"


def test_parse_reviews() -> None:
    reviews = parse_reviews(REVIEWS_HTML)

    assert [review.id for review in reviews] == [101, 102, 103]
    assert [review.score for review in reviews] == [7, 10, 1]
    assert [review.content for review in reviews] == [
        "First review",
        "Second review",
        "Third review",
    ]
    assert [review.username for review in reviews] == [
        "alice",
        "bob",
        "carol",
    ]
    assert [review.like_count for review in reviews] == [11, 3, 0]
    assert reviews[0].created_at is not None
    assert reviews[0].created_at.isoformat() == "2020-10-19T02:11:51+09:00"


def test_parse_comments_cleans_bbcode() -> None:
    comments = parse_comments(COMMENTS_PAGE_1)

    assert [comment.id for comment in comments] == [201, 202]
    assert comments[1].content == "Hello world"
    assert parse_comment_pages(COMMENTS_PAGE_1) == 2


def test_fetch_reviews_merges_reviews_then_newest_comments() -> None:
    source = JavLibraryReviewSource(gateway=FakeGateway())

    reviews = source.fetch_reviews("SSNI-888", 1, 20, "recently")

    assert reviews is not None
    assert [review.id for review in reviews] == [
        103,
        102,
        101,
        -204,
        -203,
        -202,
        -201,
    ]
    assert [review.score for review in reviews] == [1, 10, 7, 0, 0, 0, 0]
    assert reviews[-1].like_count == 4


def test_fetch_reviews_hotly_sorts_reviews_only() -> None:
    source = JavLibraryReviewSource(gateway=FakeGateway())

    reviews = source.fetch_reviews("SSNI-888", 1, 20, "hotly")

    assert reviews is not None
    assert [review.id for review in reviews] == [
        101,
        102,
        103,
        -204,
        -203,
        -202,
        -201,
    ]


def test_fetch_reviews_paginates_across_reviews_and_comments() -> None:
    source = JavLibraryReviewSource(gateway=FakeGateway())

    page_one = source.fetch_reviews("SSNI-888", 1, 5, "recently")
    page_two = source.fetch_reviews("SSNI-888", 2, 5, "recently")
    page_three = source.fetch_reviews("SSNI-888", 3, 5, "recently")

    assert page_one is not None
    assert page_two is not None
    assert page_three == []
    assert [review.id for review in page_one] == [103, 102, 101, -204, -203]
    assert [review.id for review in page_two] == [-202, -201]


def test_review_source_caches_pages() -> None:
    gateway = FakeGateway()
    source = JavLibraryReviewSource(gateway=gateway)

    source.fetch_reviews("SSNI-888", 1, 5, "recently")
    source.fetch_reviews("SSNI-888", 2, 5, "recently")

    assert gateway.client.review_calls == 1
    assert gateway.client.comment_calls.count(1) == 1
    assert gateway.client.comment_calls.count(2) == 1
