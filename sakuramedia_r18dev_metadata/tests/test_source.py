from __future__ import annotations

import gzip
from datetime import date
from pathlib import Path

import httpx
import pytest
from src.plugins import PluginImageRef

from sakuramedia_r18dev_metadata.dataset import dataset_db_path
from sakuramedia_r18dev_metadata.source import (
    R18DevError,
    R18DevMetadataSource,
    canonical_dvd_key,
    expand_gallery_urls,
    large_cover_url,
    large_sample_url,
    resolve_image_url,
)

from .helpers import SAMPLE_PG_DUMP, DummyI18n, load_builder_module


def _prepare_data_dir(tmp_path: Path) -> Path:
    builder = load_builder_module()
    dump_gz = tmp_path / "r18dotdev_dump_2026-12-08.sql.gz"
    with gzip.open(dump_gz, "wt", encoding="utf-8") as handle:
        handle.write(SAMPLE_PG_DUMP)
    out_dir = tmp_path / "dist"
    builder.build_dataset(dump_path=dump_gz, output_dir=out_dir, min_videos=1)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (out_dir / "r18dev.sqlite3").replace(dataset_db_path(data_dir))
    return data_dir


def test_url_and_code_helpers() -> None:
    assert canonical_dvd_key("SSIS-001") == "SSIS-1"
    assert canonical_dvd_key("ABP539") == "ABP-539"
    assert canonical_dvd_key("3DSVR-0123") == "3DSVR-123"
    assert canonical_dvd_key("T28-009") == "T28-9"
    assert (
        resolve_image_url("digital/amateur/simm729/simm729jp")
        == "https://pics.dmm.co.jp/digital/amateur/simm729/simm729jp.jpg"
    )
    assert expand_gallery_urls(
        "digital/amateur/simm729/simm729jp",
        "=simm729jp-|001|003",
    ) == (
        "https://pics.dmm.co.jp/digital/amateur/simm729/simm729jp-001.jpg",
        "https://pics.dmm.co.jp/digital/amateur/simm729/simm729jp-002.jpg",
        "https://pics.dmm.co.jp/digital/amateur/simm729/simm729jp-003.jpg",
    )
    # DMM 缩略封面（ps/pt）与缩略剧照（-N / js-N）自动升级为高清大图。
    assert (
        large_cover_url(
            "https://pics.dmm.co.jp/mono/movie/adult/118abf272/118abf272ps.jpg"
        )
        == "https://pics.dmm.co.jp/mono/movie/adult/118abf272/118abf272pl.jpg"
    )
    assert (
        large_cover_url(
            "https://pics.dmm.co.jp/mono/movie/adult/118abf272/118abf272pt.jpg"
        )
        == "https://pics.dmm.co.jp/mono/movie/adult/118abf272/118abf272pl.jpg"
    )
    assert (
        large_cover_url(
            "https://pics.dmm.co.jp/digital/amateur/simm729/simm729jp.jpg"
        )
        == "https://pics.dmm.co.jp/digital/amateur/simm729/simm729jp.jpg"
    )
    assert (
        large_cover_url("https://cdn.example.test/coverps.jpg")
        == "https://cdn.example.test/coverps.jpg"
    )
    assert (
        large_sample_url(
            "https://pics.dmm.co.jp/digital/video/118abf272/118abf272-1.jpg"
        )
        == "https://pics.dmm.co.jp/digital/video/118abf272/118abf272jp-1.jpg"
    )
    assert (
        large_sample_url(
            "https://pics.dmm.co.jp/digital/video/118abf272/118abf272js-2.jpg"
        )
        == "https://pics.dmm.co.jp/digital/video/118abf272/118abf272jp-2.jpg"
    )
    assert expand_gallery_urls(
        "mono/movie/adult/118abf272/118abf272ps",
        "digital/video/118abf272/118abf272-|1|2",
    ) == (
        "https://pics.dmm.co.jp/digital/video/118abf272/118abf272jp-1.jpg",
        "https://pics.dmm.co.jp/digital/video/118abf272/118abf272jp-2.jpg",
    )
    assert expand_gallery_urls(
        "mono/movie/adult/118abf272/118abf272ps",
        "!digital/video/118abf272/118abf272-1",
    ) == ("https://pics.dmm.co.jp/digital/video/118abf272/118abf272jp-1.jpg",)


def test_missing_dataset_returns_none_gracefully(tmp_path: Path) -> None:
    source = R18DevMetadataSource(
        data_dir=tmp_path / "empty-data",
        timeout_seconds=10,
        i18n=DummyI18n(),
    )
    assert source.fetch_metadata("SSIS-001") is None


def test_corrupted_dataset_raises_r18dev_error(tmp_path: Path) -> None:
    data_dir = tmp_path / "broken-data"
    data_dir.mkdir(parents=True)
    dataset_db_path(data_dir).write_bytes(b"not-a-sqlite-file")
    source = R18DevMetadataSource(
        data_dir=data_dir,
        timeout_seconds=10,
        i18n=DummyI18n(),
    )
    with pytest.raises(R18DevError, match="corrupted"):
        source.fetch_metadata("SSIS-001")


def test_fetch_metadata_bilingual_and_merged_editions(tmp_path: Path) -> None:
    data_dir = _prepare_data_dir(tmp_path)

    zh_source = R18DevMetadataSource(
        data_dir=data_dir,
        timeout_seconds=10,
        i18n=DummyI18n("zh-CN"),
        language="auto",
    )
    ssis_zh = zh_source.fetch_metadata("SSIS-001")
    assert ssis_zh is not None
    assert ssis_zh.movie_number == "SSIS-001"
    assert ssis_zh.title == "日本語タイトル\t第一弾"
    assert ssis_zh.release_date == date(2021, 2, 19)
    assert ssis_zh.duration_minutes == 147
    assert ssis_zh.maker_name == "エスワン ナンバーワンスタイル"
    assert ssis_zh.series_name == "最高シリーズ"
    assert ssis_zh.director_name == "苺原"
    assert [(a.name, a.alias_names) for a in ssis_zh.actors] == [
        ("葵つかさ", ["Tsukasa Aoi"]),
        ("乙白さやか", ["Sayaka Otoshiro"]),
    ]
    assert ssis_zh.tags == ["美乳"]
    assert ssis_zh.cover_image is not None
    assert (
        ssis_zh.cover_image.url
        == "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001pl.jpg"
    )
    assert len(ssis_zh.plot_images) == 3
    assert ssis_zh.source_id == "ssis00001"

    # ABP-539 在中文界面下取得合并自 mono 的日文标题与女优，英文界面下取得英文标题。
    abp_zh = zh_source.fetch_metadata("ABP-539")
    assert abp_zh is not None
    assert abp_zh.title == "凰かなめの極上筆おろし 10"
    assert [a.name for a in abp_zh.actors] == ["凰かなめ"]

    en_source = R18DevMetadataSource(
        data_dir=data_dir,
        timeout_seconds=10,
        i18n=DummyI18n("en"),
        language="auto",
    )
    abp_en = en_source.fetch_metadata("ABP-539")
    assert abp_en is not None
    assert abp_en.title == "Losing Your Virginity With Kaname Ohtori 10"
    assert abp_en.maker_name == "Prestige"
    assert [a.name for a in abp_en.actors] == ["Kaname Otori"]


def test_fetch_metadata_hits_amateur_without_dvd_id_and_platform_prefix(
    tmp_path: Path,
) -> None:
    data_dir = _prepare_data_dir(tmp_path)
    source = R18DevMetadataSource(
        data_dir=data_dir,
        timeout_seconds=10,
        i18n=DummyI18n("zh-CN"),
    )

    simm = source.fetch_metadata("SIMM-729")
    assert simm is not None
    assert simm.movie_number == "SIMM-729"
    assert simm.title == "ゆず"
    assert simm.release_date == date(2023, 12, 24)
    assert simm.duration_minutes == 87
    assert simm.maker_name == "しろうとまんまん"
    assert simm.tags == ["制服", "中出し"]
    assert simm.cover_image is not None
    assert (
        simm.cover_image.url
        == "https://pics.dmm.co.jp/digital/amateur/simm729/simm729jp.jpg"
    )
    assert [img.url for img in simm.plot_images] == [
        "https://pics.dmm.co.jp/digital/amateur/simm729/simm729jp-001.jpg",
        "https://pics.dmm.co.jp/digital/amateur/simm729/simm729jp-002.jpg",
        "https://pics.dmm.co.jp/digital/amateur/simm729/simm729jp-003.jpg",
    ]

    prefixed = source.fetch_metadata("345SIMM-729")
    assert prefixed is not None
    assert prefixed.movie_number == "345SIMM-729"
    assert prefixed.source_id == "simm729"

    assert source.fetch_metadata("LUXU-077") is None


def test_fetch_movie_downloads_cover_and_plots(tmp_path: Path) -> None:
    data_dir = _prepare_data_dir(tmp_path)
    fetched_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched_urls.append(str(request.url))
        if request.url.path.endswith("simm729jp-002.jpg"):
            return httpx.Response(404)
        return httpx.Response(200, content=b"\xff\xd8\xff\xd9")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = R18DevMetadataSource(
        data_dir=data_dir,
        timeout_seconds=10,
        i18n=DummyI18n("zh-CN"),
        client=client,
    )
    movie = source.fetch_movie("SIMM-729")
    assert movie is not None
    assert Path(movie.cover_image_path).is_file()
    # 3 张剧照中 1 张 404 被跳过，其余 2 张保留。
    assert len(movie.plot_image_paths) == 2
    assert all(Path(p).is_file() for p in movie.plot_image_paths)
    assert len(fetched_urls) == 4
    client.close()


def test_download_image_falls_back_dmm_padded_plot_and_reuses_unpadded_dir(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.path in {
            "/digital/video/118abw00041/118abw00041jp-1.jpg",
            "/digital/video/118abw00041/118abw00041jp-2.jpg",
            "/digital/video/118bgn00039/118bgn00039jp-1.jpg",
        }:
            return httpx.Response(
                302,
                headers={
                    "Location": "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
                },
            )
        if request.url.host == "pics.dmm.com":
            return httpx.Response(200, content=b"placeholder")
        if request.url.path in {
            "/digital/video/118abw041/118abw041jp-1.jpg",
            "/digital/video/118abw041/118abw041jp-2.jpg",
            "/digital/video/118bgn039/118bgn039jp-1.jpg",
        }:
            return httpx.Response(200, content=b"real-dmm-plot")
        return httpx.Response(404)

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )
    source = R18DevMetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=10,
        i18n=DummyI18n("zh-CN"),
        client=client,
    )
    plot1 = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/118abw00041/118abw00041jp-1.jpg"
        ),
        tmp_path / "plot-01.jpg",
    )
    plot2 = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/118abw00041/118abw00041jp-2.jpg"
        ),
        tmp_path / "plot-02.jpg",
    )
    bgn_plot = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/118bgn00039/118bgn00039jp-1.jpg"
        ),
        tmp_path / "bgn-01.jpg",
    )

    assert plot1.read_bytes() == b"real-dmm-plot"
    assert plot2.read_bytes() == b"real-dmm-plot"
    assert bgn_plot.read_bytes() == b"real-dmm-plot"
    assert requested_urls == [
        "https://pics.dmm.co.jp/digital/video/118abw00041/118abw00041jp-1.jpg",
        "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg",
        "https://pics.dmm.co.jp/digital/video/118abw041/118abw041jp-1.jpg",
        "https://pics.dmm.co.jp/digital/video/118abw041/118abw041jp-2.jpg",
        "https://pics.dmm.co.jp/digital/video/118bgn00039/118bgn00039jp-1.jpg",
        "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg",
        "https://pics.dmm.co.jp/digital/video/118bgn039/118bgn039jp-1.jpg",
    ]
    client.close()


def test_download_image_raises_when_dmm_plot_and_fallback_are_placeholders(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "pics.dmm.co.jp":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
                },
            )
        return httpx.Response(200, content=b"placeholder")

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )
    source = R18DevMetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=10,
        i18n=DummyI18n("zh-CN"),
        client=client,
    )
    target = tmp_path / "nested" / "plot-01.jpg"
    with pytest.raises(R18DevError, match="placeholder"):
        source.download_image(
            PluginImageRef(
                url="https://pics.dmm.co.jp/digital/video/118abc00001/118abc00001jp-1.jpg"
            ),
            target,
        )
    assert not target.exists()
    client.close()


def test_download_image_keeps_original_dmm_plot_when_reachable(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, content=b"origin-dmm-plot")

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )
    source = R18DevMetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=10,
        i18n=DummyI18n("zh-CN"),
        client=client,
    )
    written = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg"
        ),
        tmp_path / "plot-01.jpg",
    )

    assert written.read_bytes() == b"origin-dmm-plot"
    assert requested_urls == [
        "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg"
    ]
    client.close()


def test_download_image_upgrades_small_cover_and_falls_back_when_pl_missing(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.path == "/mono/movie/adult/118abf272/118abf272pl.jpg":
            return httpx.Response(200, content=b"hd-cover")
        if request.url.path == "/digital/video/5013tsds43015/5013tsds43015pl.jpg":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://imgsrc.dmm.com/pics/mono/movie/n/now_printing/now_printing.jpg?w=800&h=800"
                },
            )
        if request.url.host == "imgsrc.dmm.com":
            return httpx.Response(200, content=b"resized-placeholder")
        if request.url.path == "/digital/video/5013tsds43015/5013tsds43015ps.jpg":
            return httpx.Response(200, content=b"fallback-ps-cover")
        if request.url.path == "/digital/video/5013tsds43037/5013tsds43037pl.jpg":
            return httpx.Response(404)
        if request.url.path == "/digital/video/5013tsds43037/5013tsds43037pt.jpg":
            return httpx.Response(200, content=b"fallback-pt-cover")
        return httpx.Response(404)

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )
    source = R18DevMetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=10,
        i18n=DummyI18n("zh-CN"),
        client=client,
    )

    hd_cover = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/mono/movie/adult/118abf272/118abf272ps.jpg"
        ),
        tmp_path / "cover-hd.jpg",
    )
    ps_cover = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/5013tsds43015/5013tsds43015ps.jpg"
        ),
        tmp_path / "cover-ps.jpg",
    )
    pt_cover = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/5013tsds43037/5013tsds43037pt.jpg"
        ),
        tmp_path / "cover-pt.jpg",
    )

    assert hd_cover.read_bytes() == b"hd-cover"
    assert ps_cover.read_bytes() == b"fallback-ps-cover"
    assert pt_cover.read_bytes() == b"fallback-pt-cover"
    assert requested_urls == [
        "https://pics.dmm.co.jp/mono/movie/adult/118abf272/118abf272pl.jpg",
        "https://pics.dmm.co.jp/digital/video/5013tsds43015/5013tsds43015pl.jpg",
        "https://imgsrc.dmm.com/pics/mono/movie/n/now_printing/now_printing.jpg?w=800&h=800",
        "https://pics.dmm.co.jp/digital/video/5013tsds43015/5013tsds43015ps.jpg",
        "https://pics.dmm.co.jp/digital/video/5013tsds43037/5013tsds43037pl.jpg",
        "https://pics.dmm.co.jp/digital/video/5013tsds43037/5013tsds43037pt.jpg",
    ]
    client.close()
