from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path

import httpx
import pytest

from sakuramedia_r18dev_metadata.dataset import (
    DatasetSyncError,
    DatasetSyncService,
    build_candidate_urls,
    dataset_db_path,
    load_dataset_state,
)
from sakuramedia_r18dev_metadata.jobs import build_jobs

from .helpers import SAMPLE_PG_DUMP, DummyI18n, DummyReporter, load_builder_module


def _build_sample_artifacts(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    builder = load_builder_module()
    dump_gz = tmp_path / "r18dotdev_dump_2026-12-08.sql.gz"
    with gzip.open(dump_gz, "wt", encoding="utf-8") as handle:
        handle.write(SAMPLE_PG_DUMP)
    out_dir = tmp_path / "dist"
    manifest = builder.build_dataset(
        dump_path=dump_gz,
        output_dir=out_dir,
        source_url="https://example.invalid/r18dotdev_dump_2026-12-08.sql.gz",
        download_url="https://assets.example.test/r18dev.sqlite3.gz",
        min_videos=1,
    )
    return out_dir, manifest


def test_builder_filters_merges_and_encodes_dataset(tmp_path: Path) -> None:
    out_dir, manifest = _build_sample_artifacts(tmp_path)
    assert manifest["schema_version"] == 1
    assert manifest["dump_date"] == "2026-12-08"
    assert manifest["video_count"] == 3

    conn = sqlite3.connect(f"file:{out_dir / 'r18dev.sqlite3'}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT content_id, dvd_id, dvd_key, title_ja, title_en, gallery_spec, actress_ids "
            "FROM videos ORDER BY content_id"
        ).fetchall()
        assert len(rows) == 3

        by_cid = {row[0]: row for row in rows}
        # 非 AV（site_id=1）和 ebook 已被剔除；未引用的 Hollywood Studio 也被裁掉。
        assert "nonav00001" not in by_cid
        assert "ebook00001" not in by_cid
        maker_ids = {
            row[0] for row in conn.execute("SELECT id FROM makers").fetchall()
        }
        assert 99999 not in maker_ids

        # ABP-539 的 digital/mono/rental 已合并为一条，同时拥有日/英标题与回填的女优。
        abp = by_cid["118abp00539"]
        assert abp[1] == "ABP-539"
        assert abp[2] == "ABP-539"
        assert abp[3] == "凰かなめの極上筆おろし 10"
        assert abp[4] == "Losing Your Virginity With Kaname Ohtori 10"
        assert abp[5] == "=118abp00539jp-|1|2"
        assert abp[6] == "1024000"

        # SSIS-001 保留 PG COPY 转义字符（\t）并按 ordinality 排好女优顺序。
        ssis = by_cid["ssis00001"]
        assert ssis[3] == "日本語タイトル\t第一弾"
        assert ssis[5] == "=ssis00001jp-|1|3"
        assert ssis[6] == "1006229,1060823"

        # simm729（无 dvd_id）保留补零剧照范围模板。
        simm = by_cid["simm729"]
        assert simm[1] is None
        assert simm[2] is None
        assert simm[5] == "=simm729jp-|001|003"
    finally:
        conn.close()


def test_sync_service_downloads_verifies_and_skips_when_current(tmp_path: Path) -> None:
    out_dir, manifest = _build_sample_artifacts(tmp_path)
    gz_bytes = (out_dir / "r18dev.sqlite3.gz").read_bytes()
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if request.url.path.endswith("/dataset-manifest.json"):
            return httpx.Response(200, json=manifest)
        if request.url.path.endswith("/r18dev.sqlite3.gz"):
            return httpx.Response(
                200,
                content=gz_bytes,
                headers={"Content-Length": str(len(gz_bytes))},
            )
        return httpx.Response(404)

    data_dir = tmp_path / "plugin-data"
    client = httpx.Client(transport=httpx.MockTransport(handler))
    sync_service = DatasetSyncService(
        data_dir=data_dir,
        manifest_url="https://assets.example.test/dataset-manifest.json",
        timeout_seconds=10,
        download_timeout_seconds=60,
        i18n=DummyI18n(),
        client=client,
    )
    reporter = DummyReporter()

    first = sync_service.sync(reporter=reporter)
    assert first["status"] == "updated"
    assert first["dump_date"] == "2026-12-08"
    assert first["video_count"] == 3
    assert first["downloaded_bytes"] == len(gz_bytes)
    assert dataset_db_path(data_dir).is_file()
    state = load_dataset_state(data_dir)
    assert state is not None and state.dump_date == "2026-12-08"
    assert len(requests) == 2

    # 再次同步命中本地校验，只拉清单不重下压缩包。
    second = sync_service.sync(reporter=reporter)
    assert second["status"] == "up_to_date"
    assert second["downloaded_bytes"] == 0
    assert len(requests) == 3

    # 通过 JobDefinition 触发也能正常工作。
    jobs = build_jobs(sync_service)
    job_result = jobs[0].handler(reporter, {})
    assert job_result["status"] == "up_to_date"
    client.close()


def test_sync_service_rejects_bad_checksum_without_clobbering_existing_db(
    tmp_path: Path,
) -> None:
    out_dir, manifest = _build_sample_artifacts(tmp_path)
    gz_bytes = (out_dir / "r18dev.sqlite3.gz").read_bytes()
    data_dir = tmp_path / "plugin-data"
    data_dir.mkdir(parents=True)
    existing_db = dataset_db_path(data_dir)
    existing_db.write_bytes(b"existing-valid-db-sentinel")

    bad_manifest = {**manifest, "gzip_sha256": "0" * 64}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/dataset-manifest.json"):
            return httpx.Response(200, json=bad_manifest)
        return httpx.Response(200, content=gz_bytes)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    sync_service = DatasetSyncService(
        data_dir=data_dir,
        manifest_url="https://assets.example.test/dataset-manifest.json",
        timeout_seconds=10,
        download_timeout_seconds=60,
        i18n=DummyI18n(),
        client=client,
    )
    with pytest.raises(DatasetSyncError, match="SHA-256"):
        sync_service.sync()
    assert existing_db.read_bytes() == b"existing-valid-db-sentinel"
    assert list(data_dir.glob("*.tmp")) == []
    client.close()


def test_sync_service_rejects_unsupported_schema_version(tmp_path: Path) -> None:
    _, manifest = _build_sample_artifacts(tmp_path)
    future_manifest = {**manifest, "schema_version": 99}
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json=future_manifest)
        )
    )
    sync_service = DatasetSyncService(
        data_dir=tmp_path / "data",
        manifest_url="https://assets.example.test/dataset-manifest.json",
        timeout_seconds=10,
        download_timeout_seconds=60,
        i18n=DummyI18n(),
        client=client,
    )
    with pytest.raises(DatasetSyncError, match="unsupported schema"):
        sync_service.sync()
    client.close()


def test_build_candidate_urls_orders_custom_direct_and_fallbacks() -> None:
    github_url = (
        "https://github.com/tinypinglite/sakuramedia-open-plugins/"
        "releases/download/r18dev-dataset/dataset-manifest.json"
    )
    assert build_candidate_urls(github_url) == (
        github_url,
        f"https://gh-proxy.com/{github_url}",
        f"https://gh-proxy.org/{github_url}",
        f"https://hk.gh-proxy.com/{github_url}",
    )
    assert build_candidate_urls(
        github_url,
        mirror_url_prefix="https://gh-proxy.org",
    ) == (
        f"https://gh-proxy.org/{github_url}",
        github_url,
        f"https://gh-proxy.com/{github_url}",
        f"https://hk.gh-proxy.com/{github_url}",
    )
    # 非 GitHub 域名原样返回，不追加公共代理前缀。
    custom_url = "https://cdn.example.test/r18dev/dataset-manifest.json"
    assert build_candidate_urls(
        custom_url, mirror_url_prefix="https://gh-proxy.com/"
    ) == (custom_url,)


def test_sync_service_falls_back_to_mirrors_and_reuses_working_mirror(
    tmp_path: Path,
) -> None:
    out_dir, base_manifest = _build_sample_artifacts(tmp_path)
    gz_bytes = (out_dir / "r18dev.sqlite3.gz").read_bytes()
    github_manifest_url = (
        "https://github.com/tinypinglite/sakuramedia-open-plugins/"
        "releases/download/r18dev-dataset/dataset-manifest.json"
    )
    github_gz_url = (
        "https://github.com/tinypinglite/sakuramedia-open-plugins/"
        "releases/download/r18dev-dataset/r18dev.sqlite3.gz"
    )
    manifest = {**base_manifest, "download_url": github_gz_url}
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        # 模拟国内环境直连 GitHub 超时；第一个回退镜像在清单正常但大文件返回坏内容；
        # 第二个回退镜像完整可用。
        if request.url.host == "github.com":
            raise httpx.ConnectTimeout("direct github blocked")
        if request.url.host == "mirror1.example.test":
            if url.endswith("dataset-manifest.json"):
                return httpx.Response(200, json=manifest)
            return httpx.Response(200, content=b"tampered-or-html-error-page")
        if request.url.host == "mirror2.example.test":
            return httpx.Response(200, content=gz_bytes)
        return httpx.Response(502)

    data_dir = tmp_path / "plugin-data"
    client = httpx.Client(transport=httpx.MockTransport(handler))
    sync_service = DatasetSyncService(
        data_dir=data_dir,
        manifest_url=github_manifest_url,
        timeout_seconds=10,
        download_timeout_seconds=60,
        i18n=DummyI18n(),
        fallback_mirrors=(
            "https://mirror1.example.test/",
            "https://mirror2.example.test/",
        ),
        client=client,
    )

    result = sync_service.sync()
    assert result["status"] == "updated"
    assert result["source_host"] == "mirror2.example.test"
    assert result["video_count"] == 3
    assert dataset_db_path(data_dir).is_file()
    # 验证请求顺序：清单先直连失败再命中 mirror1；压缩包优先复用 mirror1（校验失败）
    # 后按候选链回退到直连（超时）和 mirror2（成功）。
    assert seen_urls == [
        github_manifest_url,
        f"https://mirror1.example.test/{github_manifest_url}",
        f"https://mirror1.example.test/{github_gz_url}",
        github_gz_url,
        f"https://mirror2.example.test/{github_gz_url}",
    ]
    client.close()
