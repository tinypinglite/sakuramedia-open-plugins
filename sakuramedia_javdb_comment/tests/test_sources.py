from __future__ import annotations

from typing import Any

from sakuramedia_javdb_comment.reviews import JavdbReviewSource


class FakeClient:
    def get_movie_reviews_by_number(
        self, movie_number: str, *, page: int, limit: int, sort_by: str
    ) -> list[dict[str, Any]]:
        return [
            {
                "id": 1,
                "score": 5,
                "content": "good",
                "created_at": "2024-01-01T00:00:00Z",
                "username": "user",
                "likes_count": 3,
                "watched_count": 1,
            }
        ]


def test_review_mapping() -> None:
    reviews = JavdbReviewSource(client=FakeClient()).fetch_reviews(
        "SSIS-001", 1, 20, "recently"
    )
    assert reviews is not None
    assert reviews[0].content == "good"
    assert reviews[0].like_count == 3
    assert reviews[0].watch_count == 1
