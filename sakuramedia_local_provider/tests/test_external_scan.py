"""本地存储插件连接级操作与外部只读扫描测试。"""

from __future__ import annotations

import pytest

from sakuramedia_local_provider.common import external_scan_root_ref
from sakuramedia_local_provider.plugin import LocalMediaProviderBundle
from src.plugins.provider_protocol import (
    ConnectionHandle,
    LibraryHandle,
    MediaHandle,
    ProviderOperationError,
    ScanRootSpec,
    supports_external_scan_storage,
)


def test_local_connection_ops_and_external_scan_lifecycle(tmp_path):
    allowed = tmp_path / "mnt"
    scan_dir = allowed / "jav"
    movie_dir = scan_dir / "SSIS-001"
    movie_dir.mkdir(parents=True)
    video_file = movie_dir / "SSIS-001.mp4"
    video_file.write_bytes(b"\x00" * 4096)
    nfo_file = movie_dir / "movie.nfo"
    nfo_file.write_text("<movie><num>SSIS-001</num></movie>", encoding="utf-8")
    cover_file = movie_dir / "fanart.jpg"
    cover_file.write_bytes(b"fake-jpg")
    # 符号链接和 @eaDir 应被跳过
    (movie_dir / "link.mp4").symlink_to(video_file)
    ea = scan_dir / "@eaDir"
    ea.mkdir()
    (ea / "thumb.jpg").write_bytes(b"skip")

    bundle = LocalMediaProviderBundle(data_dir=tmp_path / "data")
    assert bundle.supports_external_scan_sidecars is True
    prepared_conn = bundle.prepare_connection(
        submitted_config={"allowed_root_path": str(allowed)}, previous=None
    )
    conn = ConnectionHandle(
        connection_id=1,
        provider_key="local",
        connection_config=prepared_conn.connection_config,
        account_key=None,
    )
    ops = bundle.build_connection_ops(connection=conn)
    assert ops.test_connection().status == "ok"
    assert ops.get_space_usage() is not None
    page = ops.browse(parent_ref=None, cursor=None, limit=50)
    assert [e.name for e in page.entries] == ["jav"]

    library = LibraryHandle(
        library_id=10,
        provider_key="local",
        provider_config=prepared_conn.connection_config,
        library_mode="external_scan",
        library_config={},
        connection=conn,
    )
    storage = bundle.build_storage(library=library)
    assert supports_external_scan_storage(storage)

    roots = storage.validate_scan_roots(
        scan_roots=(
            ScanRootSpec(
                root_key="r1",
                root_ref=external_scan_root_ref(str(scan_dir)),
                display_path=str(scan_dir),
            ),
        )
    )
    storage.check_scan_root_available(root_ref=roots[0].root_ref)

    entries = storage.scan_external_root(root_ref=roots[0].root_ref)
    by_rel = {e.relative_path: e for e in entries}
    assert set(by_rel.keys()) == {
        "SSIS-001/SSIS-001.mp4",
        "SSIS-001/movie.nfo",
        "SSIS-001/fanart.jpg",
    }
    assert by_rel["SSIS-001/SSIS-001.mp4"].kind == "video"
    assert by_rel["SSIS-001/movie.nfo"].kind == "nfo"
    assert by_rel["SSIS-001/fanart.jpg"].kind == "image"

    indexed = storage.index_external_media(
        entry=by_rel["SSIS-001/SSIS-001.mp4"], probe_metadata=False
    )
    assert indexed.storage_ref["kind"] == "external_local_path"
    assert indexed.external_file_id == by_rel["SSIS-001/SSIS-001.mp4"].external_file_id

    # 同盘移动目录后 external_file_id (dev:ino) 保持不变
    moved_dir = scan_dir / "moved"
    moved_dir.mkdir()
    moved_video = moved_dir / "renamed.mp4"
    video_file.rename(moved_video)
    entries2 = storage.scan_external_root(root_ref=roots[0].root_ref)
    moved_entry = next(e for e in entries2 if e.relative_path == "moved/renamed.mp4")
    assert moved_entry.external_file_id == indexed.external_file_id

    # 读取侧车 NFO 与超限拒读
    raw_nfo = storage.read_sidecar_bytes(
        source_ref=by_rel["SSIS-001/movie.nfo"].source_ref, max_bytes=1024
    )
    assert b"SSIS-001" in raw_nfo
    with pytest.raises(ProviderOperationError) as err:
        storage.read_sidecar_bytes(
            source_ref=by_rel["SSIS-001/movie.nfo"].source_ref, max_bytes=4
        )
    assert err.value.code == "unsupported"

    # delete_media 对外部只读引用必须拒绝且绝不删除真实文件！
    reindexed = storage.index_external_media(entry=moved_entry, probe_metadata=False)
    media_handle = MediaHandle(
        media_id=99,
        library=library,
        storage_ref=reindexed.storage_ref,
        file_name=moved_entry.name,
        file_size_bytes=moved_entry.size_bytes,
        duration_seconds=0,
    )
    with pytest.raises(ProviderOperationError) as del_err:
        storage.delete_media(media=media_handle)
    assert del_err.value.code == "unsupported"
    assert moved_video.is_file()


def test_local_external_media_probe_exception_does_not_crash(tmp_path, monkeypatch):
    from sakuramedia_local_provider import storage as local_storage_mod

    scan_dir = tmp_path / "scan"
    scan_dir.mkdir()
    bad_video = scan_dir / "corrupt.mp4"
    bad_video.write_bytes(b"not-a-valid-mp4")

    bundle = LocalMediaProviderBundle(data_dir=tmp_path / "data")
    conn = ConnectionHandle(
        connection_id=1,
        provider_key="local",
        connection_config={},
        account_key=None,
    )
    library = LibraryHandle(
        library_id=11,
        provider_key="local",
        provider_config={},
        library_mode="external_scan",
        library_config={},
        connection=conn,
    )
    storage = bundle.build_storage(library=library)
    entries = storage.scan_external_root(root_ref=external_scan_root_ref(str(scan_dir)))

    def _boom(_path):
        raise RuntimeError("corrupt container")

    monkeypatch.setattr(local_storage_mod, "_probe_media_file", _boom)
    indexed = storage.index_external_media(entry=entries[0], probe_metadata=True)
    assert indexed.storage_ref["kind"] == "external_local_path"
    assert indexed.duration_seconds is None


def test_local_scan_external_media_directory_only_scans_parent_and_extrafanart(tmp_path):
    allowed = tmp_path / "mnt"
    scan_dir = allowed / "jav"
    movie_dir = scan_dir / "SSIS-001"
    extrafanart_dir = movie_dir / "extrafanart"
    unrelated_subdir = movie_dir / "other_sub"
    sibling_movie_dir = scan_dir / "SSIS-002"
    extrafanart_dir.mkdir(parents=True)
    unrelated_subdir.mkdir(parents=True)
    sibling_movie_dir.mkdir(parents=True)

    video_file = movie_dir / "SSIS-001.mp4"
    video_file.write_bytes(b"\x00" * 1024)
    (movie_dir / "SSIS-001.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8")
    (movie_dir / "movie.nfo").write_text("<movie><num>SSIS-001</num></movie>", encoding="utf-8")
    (movie_dir / "fanart.jpg").write_bytes(b"jpg")
    (movie_dir / "link.srt").symlink_to(movie_dir / "SSIS-001.srt")
    (extrafanart_dir / "fanart1.jpg").write_bytes(b"extra-jpg")
    (extrafanart_dir / "ignored.srt").write_text("skip", encoding="utf-8")
    (unrelated_subdir / "nested.srt").write_text("skip", encoding="utf-8")
    (sibling_movie_dir / "SSIS-002.mp4").write_bytes(b"\x00" * 1024)

    bundle = LocalMediaProviderBundle(data_dir=tmp_path / "data")
    prepared_conn = bundle.prepare_connection(
        submitted_config={"allowed_root_path": str(allowed)}, previous=None
    )
    conn = ConnectionHandle(
        connection_id=1,
        provider_key="local",
        connection_config=prepared_conn.connection_config,
        account_key=None,
    )
    library = LibraryHandle(
        library_id=10,
        provider_key="local",
        provider_config=prepared_conn.connection_config,
        library_mode="external_scan",
        library_config={},
        connection=conn,
    )
    storage = bundle.build_storage(library=library)
    root_entries = storage.scan_external_root(root_ref=external_scan_root_ref(str(scan_dir)))
    video_entry = next(e for e in root_entries if e.relative_path == "SSIS-001/SSIS-001.mp4")
    indexed = storage.index_external_media(entry=video_entry, probe_metadata=False)
    media = MediaHandle(
        media_id=1,
        library=library,
        storage_ref=indexed.storage_ref,
        file_name=video_entry.name,
        file_size_bytes=video_entry.size_bytes,
        duration_seconds=0,
    )

    dir_entries = storage.scan_external_media_directory(media=media)
    assert {e.relative_path for e in dir_entries} == {
        "SSIS-001/SSIS-001.mp4",
        "SSIS-001/SSIS-001.srt",
        "SSIS-001/movie.nfo",
        "SSIS-001/fanart.jpg",
        "SSIS-001/extrafanart/fanart1.jpg",
    }
    srt_entry = next(e for e in dir_entries if e.name == "SSIS-001.srt")
    assert storage.read_sidecar_bytes(source_ref=srt_entry.source_ref, max_bytes=1024).startswith(b"1\n")

