from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from src.plugins import PluginImageRef, PluginMovieMetadataDraft

from sakuramedia_javlibrary_metadata.client import JavLibraryError
from sakuramedia_javlibrary_metadata.metadata import JavLibraryMetadataSource
from sakuramedia_javlibrary_metadata.movie_page import MoviePageRef
from tests.fixtures import MOVIE_HTML

PAGE_URL = "https://www.f101w.com/cn/javtest001.html"


class FakeClient:
    def __init__(self):
        self.images: list[str] = []
        self.referers: list[str | None] = []
        self.fail_url: str | None = None

    def fetch_image_bytes(self, url: str, *, referer: str | None = None) -> bytes:
        if self.fail_url and url == self.fail_url:
            raise RuntimeError("image failed")
        self.images.append(url)
        self.referers.append(referer)
        return b"image-bytes"


class FakeGateway:
    def __init__(
        self,
        html: str | None = MOVIE_HTML,
        *,
        error: Exception | None = None,
    ):
        self.html = html
        self.error = error
        self.client = FakeClient()

    def get_page(self, movie_number: str):
        if self.error is not None:
            raise self.error
        if self.html is None:
            return None
        ref = MoviePageRef(
            page_id="javtest001",
            movie_number=movie_number,
            title="SSNI-888 Sample Title",
            source_url=PAGE_URL,
        )
        return ref, self.html


def test_fetch_movie(tmp_path: Path) -> None:
    gateway = FakeGateway()
    source = JavLibraryMetadataSource(
        gateway=gateway,
        data_dir=tmp_path,
    )

    metadata = source.fetch_movie("SSNI-888")

    assert metadata is not None
    assert metadata.movie_number == "SSNI-888"
    assert metadata.title == "Sample Title"
    assert metadata.release_date.isoformat() == "2020-10-19"
    assert metadata.duration_minutes == 160
    assert metadata.summary == ""
    assert metadata.maker_name == "Sample Maker"
    assert metadata.director_name == "Sample Director"
    assert metadata.series_name is None
    assert [actor.name for actor in metadata.actors] == [
        "Actress A",
        "Actress B",
    ]
    assert metadata.tags == ["Tag A", "Tag B"]
    assert metadata.source_id == "javtest001"
    assert metadata.source_url == PAGE_URL
    assert len(metadata.plot_image_paths) == 2
    assert Path(metadata.cover_image_path).is_file()
    assert all(Path(path).is_file() for path in metadata.plot_image_paths)
    assert gateway.client.images[0].endswith("ssni888pl.jpg")


def test_fetch_movie_skips_failed_plot_image(tmp_path: Path) -> None:
    gateway = FakeGateway()
    gateway.client.fail_url = (
        "https://pics.dmm.co.jp/digital/video/ssni00888/ssni00888jp-2.jpg"
    )
    source = JavLibraryMetadataSource(
        gateway=gateway,
        data_dir=tmp_path,
    )

    metadata = source.fetch_movie("SSNI-888")

    assert metadata is not None
    assert len(metadata.plot_image_paths) == 1


def test_fetch_movie_returns_none_for_incomplete_page(tmp_path: Path) -> None:
    html = MOVIE_HTML.replace(
        '<td class="text">2020-10-19</td>',
        '<td class="text">----</td>',
    )
    source = JavLibraryMetadataSource(
        gateway=FakeGateway(html),
        data_dir=tmp_path,
    )

    assert source.fetch_movie("SSNI-888") is None


def test_fetch_movie_raises_on_cover_failure(tmp_path: Path) -> None:
    gateway = FakeGateway()
    gateway.client.fail_url = (
        "https://pics.dmm.co.jp/mono/movie/adult/ssni888/ssni888pl.jpg"
    )
    source = JavLibraryMetadataSource(
        gateway=gateway,
        data_dir=tmp_path,
    )

    with pytest.raises(RuntimeError, match="image failed"):
        source.fetch_movie("SSNI-888")
    assert not list((tmp_path / "metadata-tmp").glob("**/*"))


def test_fetch_metadata_returns_draft_without_downloading_images(
    tmp_path: Path,
) -> None:
    gateway = FakeGateway()
    source = JavLibraryMetadataSource(
        gateway=gateway,
        data_dir=tmp_path,
    )

    draft = source.fetch_metadata("SSNI-888")

    assert isinstance(draft, PluginMovieMetadataDraft)
    assert draft.movie_number == "SSNI-888"
    assert draft.title == "Sample Title"
    assert draft.release_date == date(2020, 10, 19)
    assert draft.duration_minutes == 160
    assert draft.summary == ""
    assert draft.maker_name == "Sample Maker"
    assert draft.director_name == "Sample Director"
    assert draft.series_name is None
    assert [actor.name for actor in draft.actors] == ["Actress A", "Actress B"]
    assert draft.tags == ["Tag A", "Tag B"]
    assert draft.cover_image == PluginImageRef(
        url="https://pics.dmm.co.jp/mono/movie/adult/ssni888/ssni888pl.jpg",
        referer=PAGE_URL,
    )
    assert draft.plot_images == [
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/ssni00888/ssni00888jp-1.jpg",
            referer=PAGE_URL,
        ),
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/ssni00888/ssni00888jp-2.jpg",
            referer=PAGE_URL,
        ),
    ]
    assert draft.source_id == "javtest001"
    assert draft.source_url == PAGE_URL
    assert gateway.client.images == []
    assert not (tmp_path / "metadata-tmp").exists()


def test_fetch_metadata_returns_partial_draft_when_optional_fields_missing(
    tmp_path: Path,
) -> None:
    html = MOVIE_HTML.replace(
        '<td class="text">2020-10-19</td>',
        '<td class="text">----</td>',
    )
    gateway = FakeGateway(html)
    source = JavLibraryMetadataSource(gateway=gateway, data_dir=tmp_path)

    draft = source.fetch_metadata("SSNI-888")

    assert draft is not None
    assert draft.title == "Sample Title"
    assert draft.release_date is None
    assert draft.duration_minutes == 160
    assert draft.tags == ["Tag A", "Tag B"]
    assert gateway.client.images == []


def test_fetch_metadata_returns_none_when_not_found(tmp_path: Path) -> None:
    source = JavLibraryMetadataSource(
        gateway=FakeGateway(html=None),
        data_dir=tmp_path,
    )

    assert source.fetch_metadata("NOPE-999") is None


def test_fetch_metadata_and_fetch_movie_raise_on_request_failure(
    tmp_path: Path,
) -> None:
    source = JavLibraryMetadataSource(
        gateway=FakeGateway(error=JavLibraryError("request failed")),
        data_dir=tmp_path,
    )

    with pytest.raises(JavLibraryError, match="request failed"):
        source.fetch_metadata("SSNI-888")
    with pytest.raises(JavLibraryError, match="request failed"):
        source.fetch_movie("SSNI-888")


def test_fetch_metadata_raises_on_invalid_page(tmp_path: Path) -> None:
    source = JavLibraryMetadataSource(
        gateway=FakeGateway(html="<html><body>broken</body></html>"),
        data_dir=tmp_path,
    )

    with pytest.raises(JavLibraryError):
        source.fetch_metadata("SSNI-888")


def test_download_image_writes_target_and_forwards_referer(
    tmp_path: Path,
) -> None:
    gateway = FakeGateway()
    source = JavLibraryMetadataSource(gateway=gateway, data_dir=tmp_path)
    target = tmp_path / "nested" / "cover.jpg"
    ref = PluginImageRef(
        url="https://pics.dmm.co.jp/mono/movie/adult/ssni888/ssni888pl.jpg",
        referer=PAGE_URL,
    )

    written = source.download_image(ref, target)

    assert written == target
    assert target.read_bytes() == b"image-bytes"
    assert gateway.client.images == [ref.url]
    assert gateway.client.referers == [PAGE_URL]
