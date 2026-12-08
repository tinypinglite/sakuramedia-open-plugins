from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from sakuramedia_javdb_comment.client import JavdbClient
from sakuramedia_javdb_comment.id_cache import JavdbIdCache

from .helpers import FakeI18n


def _json_response(payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _reviews_payload(content: str = "good") -> dict[str, Any]:
    return {
        "success": 1,
        "data": {
            "reviews": [
                {
                    "id": 1,
                    "score": 5,
                    "content": content,
                    "username": "user",
                    "likes_count": 3,
                    "watched_count": 1,
                }
            ]
        },
    }


def _client(tmp_path: Path, handler) -> tuple[JavdbClient, httpx.Client]:
    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = JavdbClient(
        host="jdforrepam.com",
        username="user",
        password="pass",
        data_dir=tmp_path,
        timeout_seconds=5,
        max_retries=0,
        i18n=FakeI18n(),
        http_client=http_client,
    )
    return client, http_client


def test_client_login_search_and_reviews(tmp_path: Path) -> None:
    calls: list[str] = []
    token = "test-token"

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/v1/sessions":
            assert request.method == "POST"
            return _json_response({"success": 1, "data": {"token": token}})
        if "authorization" not in request.headers:
            return httpx.Response(401)
        assert request.headers["authorization"] == f"Bearer {token}"
        if request.url.path == "/api/v2/search":
            return _json_response(
                {
                    "success": 1,
                    "data": {
                        "movies": [
                            {
                                "id": "abc123",
                                "number": "SSIS-001",
                                "release_date": "2021-02-18",
                            }
                        ]
                    },
                }
            )
        if request.url.path == "/api/v1/movies/abc123/reviews":
            return _json_response(_reviews_payload())
        return httpx.Response(404)

    client, http_client = _client(tmp_path, handler)

    movie = client.find_movie("SSIS-001")
    assert movie is not None
    assert movie["id"] == "abc123"

    reviews = client.get_movie_reviews_by_number(
        "SSIS-001", page=1, limit=20, sort_by="recently"
    )
    assert reviews is not None
    assert reviews[0]["content"] == "good"

    assert calls.count("/api/v1/sessions") == 1
    assert calls.count("/api/v2/search") == 1
    assert "/api/v1/movies/abc123/reviews" in calls
    http_client.close()


def test_stale_cached_id_is_invalidated_on_404(tmp_path: Path) -> None:
    JavdbIdCache(tmp_path / "javdb" / "ids.json").set("SSIS-001", "stale")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/v1/sessions":
            return _json_response({"success": 1, "data": {"token": "token"}})
        if request.url.path == "/api/v2/search":
            return _json_response(
                {
                    "success": 1,
                    "data": {
                        "movies": [
                            {
                                "id": "fresh",
                                "number": "SSIS-001",
                                "release_date": "2021-02-18",
                            }
                        ]
                    },
                }
            )
        if request.url.path == "/api/v1/movies/stale/reviews":
            return httpx.Response(404)
        if request.url.path == "/api/v1/movies/fresh/reviews":
            return _json_response(_reviews_payload("fresh review"))
        return httpx.Response(404)

    client, http_client = _client(tmp_path, handler)

    reviews = client.get_movie_reviews_by_number(
        "SSIS-001", page=1, limit=20, sort_by="recently"
    )
    assert reviews is not None
    assert reviews[0]["content"] == "fresh review"
    assert "/api/v1/movies/stale/reviews" in calls
    assert "/api/v2/search" in calls
    assert "/api/v1/movies/fresh/reviews" in calls
    http_client.close()
