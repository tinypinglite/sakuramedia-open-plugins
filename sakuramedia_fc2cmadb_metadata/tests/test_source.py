from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from src.plugins import PluginImageRef, PluginMovieMetadataDraft

from sakuramedia_fc2cmadb_metadata.source import (
    Fc2CmadbError,
    Fc2CmadbMetadataSource,
    parse_actresses,
    parse_article,
)

from .helpers import FakeI18n

ARTICLE = (Path(__file__).parent / "data" / "article4972378.html").read_text(
    encoding="utf-8"
)


def test_parse_article_maps_fields() -> None:
    parsed = parse_article(ARTICLE, "FC2-PPV-4972378", FakeI18n())
    assert parsed is not None
    assert parsed.movie_number == "FC2-PPV-4972378"
    assert parsed.release_date == date(2026, 9, 5)
    assert parsed.duration_minutes == 77
    assert parsed.tags == ("中出し", "フェラ", "射精")
    assert parsed.cover_url == (
        "https://storage202000.contents.fc2.com/file/394/39319175/1788526478.66.jpg"
    )


def test_parse_actresses() -> None:
    payload = '{"props":{"actresses":[{"name":"七海ティナ"},{"name":"七海ティナ"}]}}'
    assert parse_actresses(payload) == ("七海ティナ",)


def _source(tmp_path: Path, handler) -> Fc2CmadbMetadataSource:
    return Fc2CmadbMetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=5,
        i18n=FakeI18n(),
        client=httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ),
    )


def _handler(request: httpx.Request) -> httpx.Response:
    if request.headers.get("x-inertia") == "true":
        return httpx.Response(
            200,
            json={"props": {"actresses": [{"name": "七海ティナ"}]}},
        )
    if request.url.path == "/articles/4972378":
        return httpx.Response(200, text=ARTICLE)
    if request.url.host == "storage202000.contents.fc2.com":
        return httpx.Response(200, content=b"image")
    return httpx.Response(404)


def test_fetch_movie_delivers_cover_and_actresses(tmp_path: Path) -> None:
    metadata = _source(tmp_path, _handler).fetch_movie("FC2-PPV-4972378")
    assert metadata is not None
    assert metadata.actors[0].name == "七海ティナ"
    assert metadata.summary == ""
    assert metadata.source_id == "4972378"
    assert Path(metadata.cover_image_path).read_bytes() == b"image"


def test_fetch_movie_returns_none_for_missing(tmp_path: Path) -> None:
    assert _source(
        tmp_path, lambda request: httpx.Response(404)
    ).fetch_movie("FC2-PPV-4972378") is None


def test_fetch_metadata_returns_draft_without_downloading_images(
    tmp_path: Path,
) -> None:
    requested_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        return _handler(request)

    draft = _source(tmp_path, handler).fetch_metadata("FC2-PPV-4972378")
    assert isinstance(draft, PluginMovieMetadataDraft)
    assert draft.movie_number == "FC2-PPV-4972378"
    assert draft.release_date == date(2026, 9, 5)
    assert draft.duration_minutes == 77
    assert draft.summary == ""
    assert draft.maker_name == "FC2-PPV"
    assert [actor.name for actor in draft.actors] == ["七海ティナ"]
    assert draft.tags == ["中出し", "フェラ", "射精"]
    assert draft.plot_images == []
    assert draft.source_id == "4972378"
    assert draft.source_url == "https://fc2cmadb.com/articles/4972378"
    assert draft.cover_image == PluginImageRef(
        url="https://storage202000.contents.fc2.com/file/394/39319175/1788526478.66.jpg",
        referer="https://fc2cmadb.com/articles/4972378",
    )
    assert requested_hosts == ["fc2cmadb.com", "fc2cmadb.com"]
    assert not (tmp_path / "data" / "metadata-tmp").exists()


def test_fetch_metadata_returns_none_for_missing(tmp_path: Path) -> None:
    assert (
        _source(tmp_path, lambda request: httpx.Response(404)).fetch_metadata(
            "FC2-PPV-4972378"
        )
        is None
    )
    assert not (tmp_path / "data" / "metadata-tmp").exists()


def test_download_image_forwards_referer_and_writes_target(tmp_path: Path) -> None:
    seen_referers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_referers.append(request.headers.get("referer"))
        if request.url.path.endswith("/empty.jpg"):
            return httpx.Response(200, content=b"")
        return httpx.Response(200, content=b"cmadb-image")

    source = _source(tmp_path, handler)
    target = tmp_path / "downloads" / "nested" / "cover.jpg"
    written = source.download_image(
        PluginImageRef(
            url="https://storage202000.contents.fc2.com/file/394/39319175/1788526478.66.jpg",
            referer="https://fc2cmadb.com/articles/4972378",
        ),
        target,
    )
    assert written == target
    assert target.read_bytes() == b"cmadb-image"

    no_ref_target = tmp_path / "downloads" / "no-ref.jpg"
    source.download_image(
        PluginImageRef(
            url="https://storage202000.contents.fc2.com/file/394/39319175/1788526478.66.jpg"
        ),
        no_ref_target,
    )
    assert no_ref_target.read_bytes() == b"cmadb-image"
    assert seen_referers == ["https://fc2cmadb.com/articles/4972378", None]

    empty_target = tmp_path / "downloads" / "empty.jpg"
    with pytest.raises(Fc2CmadbError):
        source.download_image(
            PluginImageRef(url="https://storage202000.contents.fc2.com/empty.jpg"),
            empty_target,
        )
    assert not empty_target.exists()
