"""115 网盘插件连接级操作与外部只读扫描测试。"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from sakuramedia_115_provider import storage as storage_mod
from sakuramedia_115_provider.cloud115 import (
    Cloud115DirectoryInfo,
    Cloud115Entry,
    Cloud115SpaceUsage,
)
from sakuramedia_115_provider.playback import Cloud115Playback
from sakuramedia_115_provider.plugin import Cloud115MediaProviderBundle
from sakuramedia_115_provider.settings import Cloud115ProviderSettings
from src.plugins.provider_protocol import (
    ConnectionHandle,
    LibraryHandle,
    MediaHandle,
    ProviderOperationError,
    ScanRootSpec,
    supports_external_scan_storage,
)


def test_cloud115_external_scan_readonly_and_sidecar(tmp_path, monkeypatch):
    deleted_calls: list[list[str]] = []

    class _FakeClient:
        user_id = "uid-115"

        def __init__(self, cookie: str, progress_callback=None):
            self.cookie = cookie

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def check_alive(self) -> bool:
            return True

        async def space_usage(self) -> Cloud115SpaceUsage:
            return Cloud115SpaceUsage(total_bytes=10000, used_bytes=3000, free_bytes=7000)

        async def get_video_metadata(self, pickcode: str):
            assert pickcode == "pc1"
            return {
                "container": {"duration_seconds": 3600},
                "video": {"width": 1920, "height": 1080},
            }

        async def directory_info(self, cid: str) -> Cloud115DirectoryInfo:
            if cid == "100":
                return Cloud115DirectoryInfo(name="外部片库", ancestors=(("0", "根目录"),))
            if cid == "101":
                return Cloud115DirectoryInfo(
                    name="SSIS-001", ancestors=(("0", "根目录"), ("100", "外部片库"))
                )
            raise AssertionError(f"unexpected cid {cid}")

        async def list_dir(self, cid: str, *, offset: int = 0, limit: int = 1000):
            if cid == "100":
                return (
                    (Cloud115Entry("101", "100", "SSIS-001", True, 0, None, "pcdir", 0, False),),
                    1,
                )
            return ((), 0)

        async def iter_files_recursive(self, cid: str):
            yield Cloud115Entry("f1", "101", "SSIS-001.mp4", False, 10240, "a" * 40, "pc1", 1700000000, True)
            yield Cloud115Entry("f2", "101", "movie.nfo", False, 64, "b" * 40, "pc2", 1700000000, False)
            yield Cloud115Entry("f3", "101", "fanart.jpg", False, 256, "c" * 40, "pc3", 1700000000, False)

        async def download_bytes(self, pickcode: str, *, user_agent: str, max_bytes: int):
            assert pickcode == "pc2"
            return b"<movie><num>SSIS-001</num></movie>"

        async def delete_files(self, fids, *, parent_cid):
            deleted_calls.append(list(fids))

    monkeypatch.setattr(storage_mod, "Cloud115Client", _FakeClient)

    bundle = Cloud115MediaProviderBundle(
        data_dir=tmp_path, settings=Cloud115ProviderSettings()
    )
    conn = ConnectionHandle(
        connection_id=1,
        provider_key="cloud115",
        connection_config={"device_cookie": "UID=1;CID=2;SEID=3"},
        account_key="uid-115",
    )
    ops = bundle.build_connection_ops(connection=conn)
    assert ops.test_connection().status == "ok"
    space = ops.get_space_usage()
    assert space is not None and space.free_bytes == 7000

    library = LibraryHandle(
        library_id=5,
        provider_key="cloud115",
        provider_config=conn.connection_config,
        account_key="uid-115",
        library_mode="external_scan",
        library_config={},
        connection=conn,
    )
    storage = bundle.build_storage(library=library)
    assert supports_external_scan_storage(storage)

    # 拒绝直接扫描根目录 cid="0"
    with pytest.raises(ProviderOperationError):
        storage.validate_scan_roots(
            scan_roots=(
                ScanRootSpec(
                    root_key="bad",
                    root_ref={"version": 1, "kind": "cloud115_dir", "cid": "0"},
                    display_path="/",
                ),
            )
        )

    roots = storage.validate_scan_roots(
        scan_roots=(
            ScanRootSpec(
                root_key="r1",
                root_ref={"version": 1, "kind": "cloud115_dir", "cid": "100"},
                display_path="/外部片库",
            ),
        )
    )
    storage.check_scan_root_available(root_ref=roots[0].root_ref)

    entries = storage.scan_external_root(root_ref=roots[0].root_ref)
    by_rel = {e.relative_path: e for e in entries}
    assert set(by_rel) == {
        "SSIS-001/SSIS-001.mp4",
        "SSIS-001/movie.nfo",
        "SSIS-001/fanart.jpg",
    }
    assert by_rel["SSIS-001/SSIS-001.mp4"].external_file_id == "f1"
    assert by_rel["SSIS-001/SSIS-001.mp4"].content_sha1 == "a" * 40

    indexed = storage.index_external_media(
        entry=by_rel["SSIS-001/SSIS-001.mp4"], probe_metadata=True
    )
    assert indexed.storage_ref["kind"] == "cloud115_external_media"
    assert indexed.storage_ref["read_only"] is True
    assert indexed.duration_seconds == 3600
    assert indexed.resolution == "1920x1080"
    assert indexed.video_info is not None

    # 115 播放层必须接受 cloud115_external_media
    assert (
        Cloud115Playback._pickcode(
            MediaHandle(
                media_id=10,
                library=library,
                storage_ref=indexed.storage_ref,
                file_name="SSIS-001.mp4",
                file_size_bytes=10240,
                duration_seconds=3600,
            ),
            operation="playback",
        )
        == "pc1"
    )

    raw_nfo = storage.read_sidecar_bytes(
        source_ref=by_rel["SSIS-001/movie.nfo"].source_ref, max_bytes=1024
    )
    assert b"SSIS-001" in raw_nfo

    # delete_media 对外部只读引用必须拒绝，且绝不触发 delete_files！
    media_handle = MediaHandle(
        media_id=10,
        library=library,
        storage_ref=indexed.storage_ref,
        file_name="SSIS-001.mp4",
        file_size_bytes=10240,
        duration_seconds=0,
    )
    with pytest.raises(ProviderOperationError) as err:
        storage.delete_media(media=media_handle)
    assert err.value.code == "unsupported"
    assert deleted_calls == []
