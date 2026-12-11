from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from src.plugins import PluginImageRef, PluginMovieMetadataDraft

from sakuramedia_fc2_metadata.source import (
    DEFAULT_REFERER,
    Fc2Error,
    Fc2MetadataSource,
    parse_product,
    video_id,
)

from .helpers import FakeI18n

ARTICLE = (Path(__file__).parent / "data" / "article4972378.html").read_text(
    encoding="utf-8"
)


def test_video_id_and_parse_product() -> None:
    assert video_id("FC2-PPV-4972378") == "4972378"
    parsed = parse_product(ARTICLE, "FC2-PPV-4972378", FakeI18n())
    assert parsed is not None
    assert parsed.movie_number == "FC2-PPV-4972378"
    assert parsed.release_date == date(2026, 9, 5)
    assert parsed.duration_minutes == 77
    assert parsed.tags == ("中出し", "フェラ")
    assert len(parsed.sample_urls) == 2
    assert parsed.title.startswith("【コアファン暴走】")


def _source(tmp_path: Path, handler) -> Fc2MetadataSource:
    return Fc2MetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=5,
        i18n=FakeI18n(),
        client=httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ),
    )


def _handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/article/4972378/":
        return httpx.Response(200, text=ARTICLE)
    if request.url.host == "storage202000.contents.fc2.com":
        return httpx.Response(200, content=b"image")
    return httpx.Response(404)


def test_fetch_movie_delivers_cover(tmp_path: Path) -> None:
    metadata = _source(tmp_path, _handler).fetch_movie("FC2-PPV-4972378")
    assert metadata is not None
    assert metadata.actors == []
    assert metadata.source_id == "4972378"
    assert Path(metadata.cover_image_path).read_bytes() == b"image"
    assert len(metadata.plot_image_paths) == 2
    assert all(Path(path).read_bytes() == b"image" for path in metadata.plot_image_paths)


def test_fetch_movie_returns_none_for_delisted(tmp_path: Path) -> None:
    html = "<html><title>お探しの商品が見つかりませんでした</title></html>"
    source = _source(
        tmp_path,
        lambda request: httpx.Response(200, text=html),
    )
    assert source.fetch_movie("FC2-PPV-4972378") is None


def test_fetch_metadata_returns_draft_without_downloading_images(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return _handler(request)

    draft = _source(tmp_path, handler).fetch_metadata("FC2-PPV-4972378")
    assert isinstance(draft, PluginMovieMetadataDraft)
    assert draft.movie_number == "FC2-PPV-4972378"
    assert draft.release_date == date(2026, 9, 5)
    assert draft.duration_minutes == 77
    assert draft.maker_name == "FC2-PPV"
    assert draft.actors == []
    assert draft.tags == ["中出し", "フェラ"]
    assert draft.source_id == "4972378"
    assert draft.source_url == "https://adult.contents.fc2.com/article/4972378/"
    assert draft.cover_image is not None
    assert draft.cover_image.url.startswith("https://storage202000.contents.fc2.com/")
    assert draft.cover_image.referer == draft.source_url
    assert len(draft.plot_images) == 2
    assert all(
        ref.url.startswith("https://storage202000.contents.fc2.com/")
        and ref.referer == draft.source_url
        for ref in draft.plot_images
    )
    assert requested_urls == ["https://adult.contents.fc2.com/article/4972378/"]
    assert not (tmp_path / "data" / "metadata-tmp").exists()


def test_fetch_metadata_returns_none_for_delisted(tmp_path: Path) -> None:
    html = "<html><title>お探しの商品が見つかりませんでした</title></html>"
    source = _source(
        tmp_path,
        lambda request: httpx.Response(200, text=html),
    )
    assert source.fetch_metadata("FC2-PPV-4972378") is None
    assert not (tmp_path / "data" / "metadata-tmp").exists()


def test_download_image_forwards_referer_and_falls_back(tmp_path: Path) -> None:
    seen_referers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_referers.append(request.headers.get("referer"))
        if request.url.path.endswith("/empty.jpg"):
            return httpx.Response(200, content=b"")
        return httpx.Response(200, content=b"fc2-image")

    source = _source(tmp_path, handler)
    target = tmp_path / "downloads" / "nested" / "cover.jpg"
    written = source.download_image(
        PluginImageRef(
            url="https://storage202000.contents.fc2.com/cover.jpg",
            referer="https://adult.contents.fc2.com/article/4972378/",
        ),
        target,
    )
    assert written == target
    assert target.read_bytes() == b"fc2-image"

    fallback_target = tmp_path / "downloads" / "fallback.jpg"
    source.download_image(
        PluginImageRef(url="https://storage202000.contents.fc2.com/plot.jpg"),
        fallback_target,
    )
    assert fallback_target.read_bytes() == b"fc2-image"
    assert seen_referers == [
        "https://adult.contents.fc2.com/article/4972378/",
        DEFAULT_REFERER,
    ]

    empty_target = tmp_path / "downloads" / "empty.jpg"
    with pytest.raises(Fc2Error):
        source.download_image(
            PluginImageRef(url="https://storage202000.contents.fc2.com/empty.jpg"),
            empty_target,
        )
    assert not empty_target.exists()
