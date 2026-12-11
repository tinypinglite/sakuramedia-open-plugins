from __future__ import annotations

from pathlib import Path

import httpx

from sakuramedia_javlibrary_metadata.client import JavLibraryClient
from sakuramedia_javlibrary_metadata.gateway import JavLibraryGateway
from sakuramedia_javlibrary_metadata.mapping_store import MappingStore
from sakuramedia_javlibrary_metadata.settings import Settings
from tests.fixtures import MOVIE_HTML, SEARCH_HTML

HOST = "www.f101w.com"


def _client(handler) -> JavLibraryClient:
    return JavLibraryClient(
        host=HOST,
        timeout_seconds=5,
        request_interval_seconds=0,
        transport=httpx.MockTransport(handler),
    )


def test_search_movie_prefers_non_bluray() -> None:
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        if request.url.path.endswith("vl_searchbyid.php"):
            return httpx.Response(200, text=SEARCH_HTML)
        if request.url.path.endswith("javtest001.html"):
            return httpx.Response(200, text=MOVIE_HTML)
        return httpx.Response(404)

    client = _client(handler)
    try:
        result = client.search_movie("SSNI-888")
    finally:
        client.close()

    assert result is not None
    ref, html = result
    assert ref.page_id == "javtest001"
    assert ref.movie_number == "SSNI-888"
    assert html == MOVIE_HTML
    assert any("javtest001.html" in url for url in urls)
    assert not any("javtest002.html" in url for url in urls)


def test_search_movie_accepts_direct_movie_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=MOVIE_HTML)

    client = _client(handler)
    try:
        result = client.search_movie("SSNI-888")
    finally:
        client.close()

    assert result is not None
    ref, _html = result
    assert ref.page_id == "javtest001"
    assert ref.source_url == f"https://{HOST}/cn/javtest001.html"


def test_gateway_reuses_cached_page_id(tmp_path: Path) -> None:
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        if request.url.path.endswith("vl_searchbyid.php"):
            return httpx.Response(200, text=SEARCH_HTML)
        if request.url.path.endswith("javtest001.html"):
            return httpx.Response(200, text=MOVIE_HTML)
        return httpx.Response(404)

    client = _client(handler)
    gateway = JavLibraryGateway(
        client=client,
        store=MappingStore(tmp_path / "mapping.sqlite3"),
    )
    try:
        first = gateway.get_page("SSNI-888")
        second = gateway.get_page("SSNI-888")
    finally:
        client.close()

    assert first is not None
    assert second is not None
    assert first[0].page_id == second[0].page_id == "javtest001"
    assert sum("vl_searchbyid.php" in url for url in urls) == 1


def test_fetch_page_by_id_returns_none_on_404() -> None:
    client = _client(lambda _request: httpx.Response(404))
    try:
        assert client.fetch_page_by_id("missing") is None
    finally:
        client.close()


def test_settings_normalize_host() -> None:
    assert Settings(host="https://WWW.F101W.COM/cn/").host == HOST
    assert Settings(host="www.f101w.com/").host == HOST
