from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from src.plugins import PluginImageRef, PluginMovieMetadataDraft

from sakuramedia_dmm_metadata.source import (
    DmmError,
    DmmMetadataSource,
    canonical_code,
    guessed_cid,
    guessed_cids,
    large_sample_url,
    matching_cids,
    parse_item,
)

from .helpers import FakeI18n

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
DETAIL = json.loads(
    (Path(__file__).parent / "data" / "ssis001.json").read_text(encoding="utf-8")
)["data"]["ppvContent"]


def test_code_helpers() -> None:
    assert guessed_cid("SSIS-001") == "ssis00001"
    assert guessed_cids("SSIS-001") == ["ssis00001", "ssis001"]
    assert guessed_cids("SIMM-729") == ["simm00729", "simm729"]
    assert guessed_cids("HODV-21800") == ["hodv21800"]
    assert canonical_code("SSIS-001") == canonical_code("SSIS-1")
    assert guessed_cid("not-a-number") == ""


def test_matching_cids_accepts_any_digit_prefix() -> None:
    assert matching_cids("FNS-280", ["1fns00280"]) == ["1fns00280"]
    assert matching_cids("FNS-280", ["118fns00280", "fns00280"]) == [
        "118fns00280",
        "fns00280",
    ]
    assert matching_cids("FNS-280", ["1fns00281", "1abc00280"]) == []
    assert matching_cids("259LUXU-1", ["259luxu00001", "300luxu00001"]) == [
        "259luxu00001"
    ]
    assert matching_cids("SIMM-729", ["simm729"]) == ["simm729"]
    assert matching_cids("SCUTE-1400", ["scute1400"]) == ["scute1400"]
    assert matching_cids("MAAN-900", ["h_1711maan00900", "h_1711maan00901"]) == [
        "h_1711maan00900"
    ]
    assert matching_cids("ABF-001", ["rabf001"]) == []


def test_large_sample_url() -> None:
    assert (
        large_sample_url(
            "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001-1.jpg"
        )
        == "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg"
    )
    assert (
        large_sample_url(
            "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/idpc00033/idpc00033-12.jpg"
        )
        == "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/idpc00033/idpc00033jp-12.jpg"
    )
    assert (
        large_sample_url(
            "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729js-001.jpg"
        )
        == "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp-001.jpg"
    )
    assert (
        large_sample_url(
            "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp-001.jpg"
        )
        == "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp-001.jpg"
    )
    assert (
        large_sample_url(
            "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg"
        )
        == "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg"
    )
    assert (
        large_sample_url("https://example.com/ssis00001-1.jpg")
        == "https://example.com/ssis00001-1.jpg"
    )
    assert (
        large_sample_url(
            "https://pics.dmm.co.jp/digital/video/ssis00001/cover.jpg"
        )
        == "https://pics.dmm.co.jp/digital/video/ssis00001/cover.jpg"
    )
    assert (
        large_sample_url(
            "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001-1.jpg?x=1#frag"
        )
        == "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg?x=1#frag"
    )


def test_parse_item_maps_fields() -> None:
    parsed = parse_item(DETAIL, "SSIS-001", FakeI18n())
    assert parsed.movie_number == "SSIS-001"
    assert parsed.cid == "ssis00001"
    assert parsed.release_date == date(2021, 2, 19)
    assert parsed.duration_minutes == 147
    assert parsed.maker_name == "エスワン ナンバーワンスタイル"
    assert parsed.director_name == "苺原"
    assert parsed.actors == ("葵つかさ", "乙白さやか")
    assert parsed.tags == ("3P・4P", "ドラマ")
    assert parsed.sample_urls == (
        "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg",
    )


def test_parse_item_requires_cover() -> None:
    item = {**DETAIL, "packageImage": {}, "sampleImages": []}
    with pytest.raises(DmmError):
        parse_item(item, "SSIS-001", FakeI18n())


def test_parse_item_handles_amateur_delivery_date_and_large_sample_urls() -> None:
    item = {
        **DETAIL,
        "id": "simm729",
        "floor": "AMATEUR",
        "title": "ゆず",
        "makerContentId": "SIMM-729",
        "makerReleasedAt": None,
        "deliveryStartDate": "2023-12-24T01:00:00Z",
        "duration": 5196,
        "actresses": [],
        "packageImage": {
            "largeUrl": None,
            "mediumUrl": "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp.jpg",
        },
        "sampleImages": [
            {
                "imageUrl": "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729js-001.jpg",
                "largeImageUrl": "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp-001.jpg",
            },
            {
                "imageUrl": "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729js-002.jpg",
            },
        ],
    }

    parsed = parse_item(item, "SIMM-729", FakeI18n())
    assert parsed.movie_number == "SIMM-729"
    assert parsed.cid == "simm729"
    assert parsed.release_date == date(2023, 12, 24)
    assert parsed.duration_minutes == 87
    assert (
        parsed.cover_url
        == "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp.jpg"
    )
    assert parsed.sample_urls == (
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp-001.jpg",
        "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp-002.jpg",
    )
    assert parsed.source_url == "https://video.dmm.co.jp/amateur/content/?id=simm729"


def _source(tmp_path: Path, handler) -> DmmMetadataSource:
    return DmmMetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=5,
        i18n=FakeI18n(),
        client=httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ),
    )


def _ok_handler(request: httpx.Request) -> httpx.Response:
    if request.url.host == "api.video.dmm.co.jp":
        body = json.loads(request.content)
        if body["variables"].get("id") == "ssis00001":
            return httpx.Response(200, json={"data": {"ppvContent": DETAIL}})
        return httpx.Response(200, json={"data": {"ppvContent": None}})
    if request.url.host == "pics.dmm.co.jp":
        if request.url.path.endswith("/ssis00001-1.jpg"):
            return httpx.Response(404)
        return httpx.Response(200, content=b"image-bytes")
    return httpx.Response(404)


def test_fetch_movie_delivers_images(tmp_path: Path) -> None:
    metadata = _source(tmp_path, _ok_handler).fetch_movie("SSIS-001")
    assert metadata is not None
    assert metadata.summary == "S1スリム美女優の豪華共演エモドラマ作！"
    assert metadata.source_id == "ssis00001"
    assert Path(metadata.cover_image_path).read_bytes() == b"image-bytes"
    assert len(metadata.plot_image_paths) == 1


def test_fetch_movie_returns_none_for_mismatch(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.video.dmm.co.jp":
            return httpx.Response(200, json={"data": {"ppvContent": DETAIL}})
        return httpx.Response(200, content=b"image-bytes")

    assert _source(tmp_path, handler).fetch_movie("ABCD-999") is None


def test_fetch_movie_resolves_one_digit_prefix_cid_via_search(
    tmp_path: Path,
) -> None:
    detail = {
        **DETAIL,
        "id": "1fns00280",
        "makerContentId": "FNS-280",
        "sampleImages": [],
        "packageImage": {
            "largeUrl": "https://pics.dmm.co.jp/digital/video/1fns00280/1fns00280pl.jpg"
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.video.dmm.co.jp":
            variables = json.loads(request.content)["variables"]
            if "queryWord" in variables:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "legacySearchPPV": {
                                "result": {"contents": [{"id": "1fns00280"}]}
                            }
                        }
                    },
                )
            if variables.get("id") == "1fns00280":
                return httpx.Response(200, json={"data": {"ppvContent": detail}})
            return httpx.Response(200, json={"data": {"ppvContent": None}})
        return httpx.Response(200, content=b"image-bytes")

    metadata = _source(tmp_path, handler).fetch_movie("FNS-280")
    assert metadata is not None
    assert metadata.source_id == "1fns00280"
    assert metadata.movie_number == "FNS-280"


def test_fetch_metadata_resolves_amateur_cid_without_search(tmp_path: Path) -> None:
    seen_variables: list[dict] = []
    amateur_detail = {
        **DETAIL,
        "id": "simm729",
        "floor": "AMATEUR",
        "title": "ゆず",
        "makerContentId": "SIMM-729",
        "makerReleasedAt": None,
        "deliveryStartDate": "2023-12-24T01:00:00Z",
        "duration": 5196,
        "packageImage": {
            "largeUrl": None,
            "mediumUrl": "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp.jpg",
        },
        "sampleImages": [
            {
                "imageUrl": "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729js-001.jpg",
                "largeImageUrl": "https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp-001.jpg",
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        variables = json.loads(request.content)["variables"]
        seen_variables.append(variables)
        if variables.get("id") == "simm729":
            return httpx.Response(200, json={"data": {"ppvContent": amateur_detail}})
        return httpx.Response(200, json={"data": {"ppvContent": None}})

    draft = _source(tmp_path, handler).fetch_metadata("SIMM-729")
    assert draft is not None
    assert draft.movie_number == "SIMM-729"
    assert draft.source_id == "simm729"
    assert draft.release_date == date(2023, 12, 24)
    assert draft.source_url == "https://video.dmm.co.jp/amateur/content/?id=simm729"
    assert draft.plot_images == [
        PluginImageRef(
            url="https://awsimgsrc.dmm.co.jp/pics_dig/digital/amateur/simm729/simm729jp-001.jpg",
            referer="https://video.dmm.co.jp/",
        )
    ]
    assert seen_variables == [{"id": "simm00729"}, {"id": "simm729"}]


def test_fetch_metadata_resolves_letter_underscore_prefix_cid_via_search(
    tmp_path: Path,
) -> None:
    detail = {
        **DETAIL,
        "id": "h_1711maan00900",
        "floor": "AV",
        "makerContentId": "MAAN-900",
        "sampleImages": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        variables = json.loads(request.content)["variables"]
        if "queryWord" in variables:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "legacySearchPPV": {
                            "result": {"contents": [{"id": "h_1711maan00900"}]}
                        }
                    }
                },
            )
        if variables.get("id") == "h_1711maan00900":
            return httpx.Response(200, json={"data": {"ppvContent": detail}})
        return httpx.Response(200, json={"data": {"ppvContent": None}})

    draft = _source(tmp_path, handler).fetch_metadata("MAAN-900")
    assert draft is not None
    assert draft.source_id == "h_1711maan00900"
    assert draft.movie_number == "MAAN-900"


def test_fetch_metadata_returns_draft_without_downloading_images(
    tmp_path: Path,
) -> None:
    requested_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        return _ok_handler(request)

    draft = _source(tmp_path, handler).fetch_metadata("SSIS-001")
    assert isinstance(draft, PluginMovieMetadataDraft)
    assert draft.movie_number == "SSIS-001"
    assert draft.release_date == date(2021, 2, 19)
    assert draft.duration_minutes == 147
    assert draft.summary == "S1スリム美女優の豪華共演エモドラマ作！"
    assert draft.maker_name == "エスワン ナンバーワンスタイル"
    assert draft.director_name == "苺原"
    assert [actor.name for actor in draft.actors] == ["葵つかさ", "乙白さやか"]
    assert draft.tags == ["3P・4P", "ドラマ"]
    assert draft.source_id == "ssis00001"
    assert draft.source_url == "https://video.dmm.co.jp/av/content/?id=ssis00001"
    assert draft.cover_image == PluginImageRef(
        url="https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001pl.jpg",
        referer="https://video.dmm.co.jp/",
    )
    assert draft.plot_images == [
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg",
            referer="https://video.dmm.co.jp/",
        )
    ]
    assert requested_hosts == ["api.video.dmm.co.jp"]
    assert not (tmp_path / "data" / "metadata-tmp").exists()


def test_fetch_metadata_returns_none_for_mismatch(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.video.dmm.co.jp":
            return httpx.Response(200, json={"data": {"ppvContent": DETAIL}})
        raise AssertionError("fetch_metadata must not request images")

    assert _source(tmp_path, handler).fetch_metadata("ABCD-999") is None
    assert not (tmp_path / "data" / "metadata-tmp").exists()


def test_download_image_writes_target_path_and_referer(tmp_path: Path) -> None:
    seen_referers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_referers.append(request.headers.get("referer"))
        if request.url.path.endswith("/empty.jpg"):
            return httpx.Response(200, content=b"")
        return httpx.Response(200, content=b"dmm-image")

    source = _source(tmp_path, handler)
    target = tmp_path / "downloads" / "nested" / "cover.jpg"
    written = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001pl.jpg",
            referer="https://video.dmm.co.jp/av/content/?id=ssis00001",
        ),
        target,
    )
    assert written == target
    assert target.read_bytes() == b"dmm-image"

    fallback_target = tmp_path / "downloads" / "fallback.jpg"
    source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg"
        ),
        fallback_target,
    )
    assert fallback_target.read_bytes() == b"dmm-image"
    assert seen_referers == [
        "https://video.dmm.co.jp/av/content/?id=ssis00001",
        "https://video.dmm.co.jp/",
    ]

    empty_target = tmp_path / "downloads" / "empty.jpg"
    with pytest.raises(DmmError):
        source.download_image(
            PluginImageRef(url="https://pics.dmm.co.jp/empty.jpg"),
            empty_target,
        )
    assert not empty_target.exists()
