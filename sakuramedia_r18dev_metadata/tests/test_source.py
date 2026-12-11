from __future__ import annotations

import gzip
from datetime import date
from pathlib import Path

import httpx
import pytest

from sakuramedia_r18dev_metadata.dataset import dataset_db_path
from sakuramedia_r18dev_metadata.source import (
    R18DevError,
    R18DevMetadataSource,
    canonical_dvd_key,
    expand_gallery_urls,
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
