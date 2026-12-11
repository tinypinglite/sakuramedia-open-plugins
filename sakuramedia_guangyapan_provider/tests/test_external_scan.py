"""光鸭云盘插件连接级操作与外部只读扫描测试。"""

from __future__ import annotations

import pytest

from sakuramedia_guangyapan_provider import storage as storage_mod
from sakuramedia_guangyapan_provider.plugin import GuangyapanMediaProviderBundle
from src.plugins.provider_protocol import (
    ConnectionHandle,
    LibraryHandle,
    MediaHandle,
    ProviderOperationError,
    ScanRootSpec,
    supports_external_scan_storage,
)


def test_guangyapan_external_scan_video_only_and_readonly_delete(tmp_path, monkeypatch):
    delete_calls: list[list[str]] = []

    class _FakeClient:
        def __init__(self, refresh_token: str):
            self.refresh_token = refresh_token

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def user_me(self):
            return {"sub": "gy-user-1"}

        def assets(self):
            return {"totalSpaceSize": 10000, "usedSpaceSize": 3000}

        def list_files(self, *, parent_id: str, page: int = 0, page_size: int = 100):
            assert parent_id == ""
            return (
                [{"fileId": "dir-root", "parentId": "", "fileName": "外部目录", "resType": 2}],
                1,
            )

        def file_detail(self, file_id: str):
            if file_id == "dir-root":
                return {"fileId": "dir-root", "fileName": "外部目录", "resType": 2, "parentId": ""}
            if file_id == "f-nfo":
                return {"fileId": "f-nfo", "fileName": "movie.nfo", "resType": 1, "fileSize": 32}
            return None

        def list_all(self, *, page_no: int = 0, page_size: int = 1000):
            return (
                [
                    {"fileId": "dir-root", "parentId": "", "fileName": "外部目录", "resType": 2},
                    {"fileId": "dir-m", "parentId": "dir-root", "fileName": "ABP-100", "resType": 2},
                    {
                        "fileId": "f-vid",
                        "parentId": "dir-m",
                        "fileName": "ABP-100.mp4",
                        "resType": 1,
                        "fileType": 2,
                        "fileSize": 8192,
                        "md5": "a" * 32,
                        "gcid": "B" * 40,
                    },
                    {
                        "fileId": "f-nfo",
                        "parentId": "dir-m",
                        "fileName": "movie.nfo",
                        "resType": 1,
                        "fileSize": 32,
                    },
                    {
                        "fileId": "f-img",
                        "parentId": "dir-m",
                        "fileName": "poster.jpg",
                        "resType": 1,
                        "fileSize": 512,
                    },
                    {
                        "fileId": "f-sub",
                        "parentId": "dir-m",
                        "fileName": "ABP-100.ass",
                        "resType": 1,
                        "fileSize": 256,
                    },
                ],
                False,
            )

        def delete_files(self, file_ids):
            delete_calls.append(list(file_ids))
            return "task-del"

    monkeypatch.setattr(storage_mod, "GuangyapanClient", _FakeClient)
    monkeypatch.setattr(
        storage_mod,
        "load_library_tree",
        lambda client, progress_callback=None: __import__(
            "sakuramedia_guangyapan_provider.library_tree", fromlist=["LibraryTree"]
        ).LibraryTree(tuple(client.list_all()[0])),
    )

    monkeypatch.setattr(
        storage_mod,
        "_probe_video",
        lambda *, reader_factory: {
            "duration_seconds": 1800,
            "resolution": "1920x1080",
            "video_info": {"duration": 1800, "resolution": {"width": 1920, "height": 1080}},
        },
    )

    bundle = GuangyapanMediaProviderBundle(data_dir=tmp_path)
    assert bundle.supports_external_scan_sidecars is False
    conn = ConnectionHandle(
        connection_id=1,
        provider_key="guangyapan",
        connection_config={"refresh_token": "gy.secret"},
        account_key="gy-user-1",
    )
    ops = bundle.build_connection_ops(connection=conn)
    assert ops.test_connection().status == "ok"
    space = ops.get_space_usage()
    assert space is not None and space.free_bytes == 7000
    browse_page = ops.browse(parent_ref=None, cursor=None, limit=50)
    assert [e.name for e in browse_page.entries] == ["外部目录"]
    assert browse_page.next_cursor is None

    library = LibraryHandle(
        library_id=2,
        provider_key="guangyapan",
        provider_config=conn.connection_config,
        account_key="gy-user-1",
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
                root_ref={"v": 1, "kind": "guangyapan_dir", "file_id": "dir-root"},
                display_path="/外部目录",
            ),
        )
    )
    storage.check_scan_root_available(root_ref=roots[0].root_ref)

    entries = storage.scan_external_root(root_ref=roots[0].root_ref)
    by_rel = {e.relative_path: e for e in entries}
    assert set(by_rel) == {"ABP-100/ABP-100.mp4"}
    assert by_rel["ABP-100/ABP-100.mp4"].kind == "video"
    assert by_rel["ABP-100/ABP-100.mp4"].content_md5 == "a" * 32
    assert by_rel["ABP-100/ABP-100.mp4"].content_gcid == "B" * 40

    indexed = storage.index_external_media(
        entry=by_rel["ABP-100/ABP-100.mp4"], probe_metadata=True
    )
    assert indexed.storage_ref["kind"] == "guangyapan_external_media"
    assert indexed.storage_ref["read_only"] is True
    assert indexed.duration_seconds == 1800
    assert indexed.resolution == "1920x1080"
    assert indexed.video_info is not None

    with pytest.raises(ProviderOperationError) as sidecar_err:
        storage.read_sidecar_bytes(
            source_ref=by_rel["ABP-100/ABP-100.mp4"].source_ref, max_bytes=1024
        )
    assert sidecar_err.value.code == "unsupported"

    # delete_media 严禁将外部文件移入回收站！
    media_handle = MediaHandle(
        media_id=7,
        library=library,
        storage_ref=indexed.storage_ref,
        file_name="ABP-100.mp4",
        file_size_bytes=8192,
        duration_seconds=0,
    )
    with pytest.raises(ProviderOperationError) as err:
        storage.delete_media(media=media_handle)
    assert err.value.code == "unsupported"
    assert delete_calls == []
