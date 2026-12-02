from __future__ import annotations

import httpx
import pytest

from sakuramedia_new_more_movies.dmm_client import (
    DmmHistoryClient,
    DmmHistoryError,
    DmmHistoryItem,
    parse_dmm_history_page,
)


def test_parse_dmm_history_page_uses_host_parser_and_skips_unparsed() -> None:
    payload = {
        "data": {
            "legacySearchPPV": {
                "result": {
                    "contents": [
                        {
                            "id": "sone00614",
                            "bookmarkCount": 177519,
                            "review": {"average": 4.68, "count": 1800},
                        },
                        {
                            "id": "1stars00995",
                            "bookmarkCount": 22175,
                            "review": {"average": 4.2, "count": 90},
                        },
                        {
                            "id": "123456",
                            "bookmarkCount": 9999,
                            "review": {"average": 4.0, "count": 10},
                        },
                        {
                            "id": "",
                            "bookmarkCount": 100,
                            "review": None,
                        },
                    ]
                }
            }
        }
    }

    page = parse_dmm_history_page(payload, offset=120)

    assert page.raw_count == 4
    assert page.unparsed_count == 2
    assert page.items == (
        DmmHistoryItem("sone00614", "SONE-614", 177519, 1800, 4.68, 121),
        DmmHistoryItem("1stars00995", "STARS-995", 22175, 90, 4.2, 122),
    )


def test_parse_dmm_history_page_raises_on_graphql_errors() -> None:
    with pytest.raises(DmmHistoryError, match="GraphQL"):
        parse_dmm_history_page(
            {"errors": [{"message": "offset out of range"}]},
            offset=0,
        )


def test_dmm_history_client_sends_graphql_and_retries_503() -> None:
    attempts = 0
    sleeps: list[float] = []
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503)
        import json

        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "data": {
                    "legacySearchPPV": {
                        "result": {
                            "contents": [
                                {
                                    "id": "1sdmm00201",
                                    "bookmarkCount": 86215,
                                    "review": {"average": 4.5, "count": 120},
                                }
                            ]
                        }
                    }
                }
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = DmmHistoryClient(
        timeout_seconds=10.0,
        max_retries=2,
        http_client=http,
        sleep=sleeps.append,
    )
    try:
        page = client.fetch_page(offset=240, limit=120)
    finally:
        client.close()
        http.close()

    assert attempts == 2
    assert sleeps == [1.0]
    assert seen_bodies[0]["variables"] == {"limit": 120, "offset": 240}
    assert page.items[0].movie_number == "SDMM-201"
    assert page.items[0].rank_order == 241
