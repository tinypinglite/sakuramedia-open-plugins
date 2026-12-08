"""JavDB 评论到宿主评论契约的映射。"""

from __future__ import annotations

from typing import Any

from src.plugins import PluginMovieReview

from .client import JavdbClient
from .utils import safe_int


class JavdbReviewSource:
    def __init__(self, *, client: JavdbClient):
        self.client = client

    def fetch_reviews(
        self,
        movie_number: str,
        page: int,
        page_size: int,
        sort: str,
    ) -> list[PluginMovieReview] | None:
        sort_by = sort if sort in {"recently", "hotly"} else "recently"
        reviews = self.client.get_movie_reviews_by_number(
            movie_number,
            page=page,
            limit=page_size,
            sort_by=sort_by,
        )
        if reviews is None:
            return None
        return [self._build_review(review) for review in reviews]

    @staticmethod
    def _build_review(review: dict[str, Any]) -> PluginMovieReview:
        return PluginMovieReview(
            id=safe_int(review.get("id"), 0),
            score=safe_int(review.get("score"), 0),
            content=str(review.get("content") or ""),
            created_at=review.get("created_at"),
            username=str(review.get("username") or ""),
            like_count=max(safe_int(review.get("likes_count"), 0), 0),
            watch_count=max(safe_int(review.get("watched_count"), 0), 0),
        )
