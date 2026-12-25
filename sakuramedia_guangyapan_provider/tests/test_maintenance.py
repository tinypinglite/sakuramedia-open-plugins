"""维护任务单测：回收站清空要轮询确认，空目录清理只删「整棵子树都空」的最上层目录。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from sakuramedia_guangyapan_provider import maintenance as maintenance_module
from sakuramedia_guangyapan_provider.maintenance import (
    cleanup_empty_media_dirs,
    clear_recycle_bin,
)

MEDIA_ROOT = "100"


class FakeClient:
    def __init__(self) -> None:
        self.tree: dict[str, list[dict[str, Any]]] = {MEDIA_ROOT: []}
        self.recycle_bin: list[dict[str, Any]] = []
        self.recycle_clears = 0
        self.recycle_cleared_after = 1
        self.deleted: list[list[str]] = []
        self.list_calls: dict[str, int] = {}
        self.grow_after_first_list: dict[str, dict[str, Any]] = {}

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def list_files(self, *, parent_id: str = "", page: int = 0, page_size: int = 100,
                   dir_type: int | None = None, **_kwargs):
        if dir_type == 4:
            items = list(self.recycle_bin)
            return items[:page_size], len(items)
        if parent_id == "*":
            seen = self.list_calls.get(parent_id, 0) + 1
            self.list_calls[parent_id] = seen
            items = []
            for current_parent, entries in self.tree.items():
                for entry in entries:
                    item = dict(entry)
                    item.setdefault("parentId", current_parent)
                    items.append(item)
            if seen > 1:
                for extra_parent, extra in self.grow_after_first_list.items():
                    expanded = dict(extra)
                    expanded.setdefault("parentId", extra_parent)
                    items.append(expanded)
            items.sort(key=lambda item: str(item.get("fileName") or "").casefold())
            return items[page * page_size : (page + 1) * page_size], len(items)
        seen = self.list_calls.get(parent_id, 0) + 1
        self.list_calls[parent_id] = seen
        extra = self.grow_after_first_list.get(parent_id)
        if extra is not None and seen > 1:
            return [extra], 1
        items = list(self.tree.get(parent_id, []))
        return items[page * page_size : (page + 1) * page_size], len(items)

    def recycle_bin_total(self) -> int:
        return len(self.recycle_bin)

    def clear_recycle_bin(self) -> None:
        self.recycle_clears += 1

    def delete_files(self, file_ids: list[str]) -> str:
        self.deleted.append(list(file_ids))
        for file_id in file_ids:
            for items in self.tree.values():
                items[:] = [item for item in items if item["fileId"] != file_id]
        return "task-delete"

    def wait_task(self, task_id: str, **_kwargs) -> None:
        return None


class FakeReporter:
    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    def progress_callback(self, payload: dict[str, Any]) -> None:
        self.payloads.append(payload)


def _library(library_id: int = 7, *, refresh_token: str = "gy.test") -> SimpleNamespace:
    return SimpleNamespace(
        id=library_id,
        provider_config={"refresh_token": refresh_token, "media_root_id": MEDIA_ROOT},
    )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    fake = FakeClient()
    monkeypatch.setattr(maintenance_module, "GuangyapanClient", lambda _token: fake)
    monkeypatch.setattr(maintenance_module, "CLEAR_RECYCLE_POLL_SECONDS", 0.0)
    monkeypatch.setattr(maintenance_module, "_load_media_libraries", lambda: (_library(),))
    return fake


def test_clear_recycle_bin_requires_confirmation() -> None:
    with pytest.raises(ValidationError):
        clear_recycle_bin(None, {})
    with pytest.raises(ValidationError):
        clear_recycle_bin(None, {"confirm": False})
    with pytest.raises(ValidationError):
        cleanup_empty_media_dirs(None, None)


def test_clear_recycle_bin_skips_empty_bin(client: FakeClient) -> None:
    stats = clear_recycle_bin(None, {"confirm": True})

    assert stats == {"libraries": 1, "entries_before": 0, "cleared_libraries": 0, "failed_libraries": 0}
    assert client.recycle_clears == 0


def test_clear_recycle_bin_polls_until_empty(client: FakeClient) -> None:
    client.recycle_bin = [{"fileId": "1"}, {"fileId": "2"}]
    drained = {"value": False}

    def fake_total() -> int:
        if client.recycle_clears and not drained["value"]:
            # 第一次查询仍然是旧的（实测调用后约 1 分钟才真正清空）
            drained["value"] = True
            return 2
        return 0 if client.recycle_clears else 2

    client.recycle_bin_total = fake_total  # type: ignore[assignment]
    reporter = FakeReporter()

    stats = clear_recycle_bin(reporter, {"confirm": True})

    assert client.recycle_clears == 1
    assert stats["entries_before"] == 2
    assert stats["cleared_libraries"] == 1
    assert stats["failed_libraries"] == 0
    assert any("回收站" in payload["text"] for payload in reporter.payloads)


def test_clear_recycle_bin_counts_failed_library(client: FakeClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        maintenance_module,
        "_load_media_libraries",
        lambda: (_library(refresh_token=""),),
    )

    stats = clear_recycle_bin(None, {"confirm": True})

    assert stats["failed_libraries"] == 1


def test_cleanup_deletes_only_topmost_empty_directories(client: FakeClient) -> None:
    # 100（媒体根）
    #  ├─ 1 jav/            → 2（有文件）
    #  └─ 3 空目录/         → 4（空）—— 父目录一起删，4 不单独列
    client.tree = {
        MEDIA_ROOT: [
            {"fileId": "1", "fileName": "jav", "resType": 2},
            {"fileId": "3", "fileName": "空目录", "resType": 2},
        ],
        "1": [{"fileId": "2", "fileName": "ABC-123", "resType": 2}],
        "2": [{"fileId": "9", "fileName": "ABC-123.mp4", "resType": 1, "fileSize": 10}],
        "3": [{"fileId": "4", "fileName": "sub", "resType": 2}],
        "4": [],
    }

    stats = cleanup_empty_media_dirs(None, {"confirm": True})

    assert client.deleted == [["3"]]
    assert stats["deleted_directories"] == 1
    assert stats["scanned_directories"] == 5
    assert stats["skipped_directories"] == 1
    assert stats["failed_libraries"] == 0


def test_cleanup_keeps_media_root_even_when_empty(client: FakeClient) -> None:
    client.tree = {MEDIA_ROOT: []}
    list_calls = 0
    orig_list = client.list_files

    def counting_list(*args, **kwargs):
        nonlocal list_calls
        list_calls += 1
        return orig_list(*args, **kwargs)

    client.list_files = counting_list  # type: ignore[method-assign]
    stats = cleanup_empty_media_dirs(None, {"confirm": True})

    assert client.deleted == []
    assert stats["deleted_directories"] == 0
    assert list_calls == 1


def test_cleanup_sees_empty_directory_after_large_first_page(
    client: FakeClient,
) -> None:
    client.tree = {
        MEDIA_ROOT: [
            {
                "fileId": f"file-{index}",
                "fileName": f"file-{index}.mp4",
                "resType": 1,
                "fileSize": 1,
            }
            for index in range(250)
        ]
        + [{"fileId": "3", "fileName": "空目录", "resType": 2}],
        "3": [],
    }

    stats = cleanup_empty_media_dirs(None, {"confirm": True})

    assert client.deleted == [["3"]]
    assert stats["deleted_directories"] == 1


def test_cleanup_rechecks_before_deleting(client: FakeClient) -> None:
    client.tree = {
        MEDIA_ROOT: [{"fileId": "3", "fileName": "空目录", "resType": 2}],
        "3": [],
    }
    # 扫描之后、删除之前目录里出现了文件（导入任务正在写）
    client.grow_after_first_list = {"3": {"fileId": "9", "fileName": "x.mp4", "resType": 1, "fileSize": 1}}

    stats = cleanup_empty_media_dirs(None, {"confirm": True})

    assert client.deleted == []
    assert stats["deleted_directories"] == 0
    assert stats["skipped_directories"] == 1


def test_cleanup_counts_failed_library(client: FakeClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        maintenance_module,
        "_load_media_libraries",
        lambda: (SimpleNamespace(id=9, provider_config={}),),
    )

    stats = cleanup_empty_media_dirs(None, {"confirm": True})

    assert stats["failed_libraries"] == 1


class _DownloadCleanupClient:
    def __init__(
        self,
        *,
        child_entries: list[dict[str, Any]] | None = None,
        fail_delete: Exception | bool = False,
    ) -> None:
        self.child_entries = list(child_entries or [])
        self.fail_delete = fail_delete
        self.entered = 0
        self.events: list[tuple[str, list[str]]] = []
        self.deleted_tasks: list[list[str]] = []
        self.deleted_dirs: list[list[str]] = []

    def __enter__(self) -> _DownloadCleanupClient:
        self.entered += 1
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def all_entries(self, *, parent_id: str = "", page_size: int = 1000):
        return iter(self.child_entries)

    def cloud_delete_tasks(self, task_ids: list[str]) -> None:
        self.events.append(("task", list(task_ids)))
        self.deleted_tasks.append(list(task_ids))

    def delete_files_permanently(self, file_ids: list[str]) -> None:
        self.events.append(("dir", list(file_ids)))
        if isinstance(self.fail_delete, Exception):
            raise self.fail_delete
        if self.fail_delete:
            from sakuramedia_guangyapan_provider.exceptions import GuangyapanError

            raise GuangyapanError("temporary")
        self.deleted_dirs.append(list(file_ids))
        removed = set(file_ids)
        self.child_entries = [
            item for item in self.child_entries if item.get("fileId") not in removed
        ]


def test_cleanup_imported_downloads_requires_confirmation_when_flagged(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(
        maintenance_module,
        "_load_media_libraries",
        lambda: pytest.fail("未确认时不应读取清理数据"),
    )
    with pytest.raises(ValidationError):
        maintenance_module.cleanup_imported_downloads(
            None, {}, data_dir=tmp_path, require_confirm=True
        )
    with pytest.raises(ValidationError):
        maintenance_module.cleanup_imported_downloads(
            None, {"confirm": False}, data_dir=tmp_path, require_confirm=True
        )


def test_cleanup_imported_downloads_deletes_once_and_never_deletes_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from sakuramedia_guangyapan_provider.journal import OperationJournal

    info_hash_1 = "a" * 40
    info_hash_2 = "b" * 40
    library = SimpleNamespace(
        id=7,
        provider_config={
            "refresh_token": "gy.test",
            "media_root_id": MEDIA_ROOT,
            "downloads_root_id": "dl-root",
        },
    )
    journal = OperationJournal(tmp_path, namespace="downloads-7")
    journal.put(
        info_hash_1,
        {"task_id": "cloud-1", "dir_id": "dir-1", "remote_id": info_hash_1},
    )
    # 即使 journal 里的 dir_id 异常指向下载根目录，也绝不能删根目录。
    journal.put(
        info_hash_2,
        {"task_id": "cloud-2", "dir_id": "dl-root", "remote_id": info_hash_2},
    )
    fake_client = _DownloadCleanupClient(
        child_entries=[
            {"fileId": "dir-1", "fileName": "A-1", "resType": 2},
            {"fileId": "loose-file", "fileName": "loose.mp4", "resType": 1},
        ]
    )
    tasks = (
        SimpleNamespace(id=11, remote_id=info_hash_1),
        SimpleNamespace(id=12, remote_id=info_hash_2),
    )
    monkeypatch.setattr(maintenance_module, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(
        maintenance_module, "_load_completed_download_tasks", lambda _lib_id: tasks
    )
    monkeypatch.setattr(maintenance_module, "GuangyapanClient", lambda _t: fake_client)

    first = maintenance_module.cleanup_imported_downloads(
        FakeReporter(), {}, data_dir=tmp_path
    )
    assert first["deleted_tasks"] == 2
    assert first["deleted_directories"] == 1
    assert fake_client.deleted_tasks == [["cloud-1"], ["cloud-2"]]
    assert fake_client.deleted_dirs == [["dir-1"]]
    assert fake_client.events[:2] == [("dir", ["dir-1"]), ("task", ["cloud-1"])]
    assert journal.items() == {}
    assert fake_client.entered == 1

    # journal 已空，二次执行不得发起任何光鸭网络请求。
    second = maintenance_module.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert second["checked_tasks"] == 0
    assert fake_client.entered == 1


def test_cleanup_imported_downloads_only_deletes_direct_child_dirs_and_skips_shared(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from sakuramedia_guangyapan_provider.journal import OperationJournal

    hash_outside = "1" * 40
    hash_file = "2" * 40
    hash_media = "3" * 40
    hash_shared_done = "4" * 40
    hash_shared_pending = "5" * 40
    library = SimpleNamespace(
        id=7,
        provider_config={
            "refresh_token": "gy.test",
            "media_root_id": MEDIA_ROOT,
            "downloads_root_id": "dl-root",
        },
    )
    journal = OperationJournal(tmp_path, namespace="downloads-7")
    # 指向下载根以外目录（如用户移走或下载根祖先），绝不能永久删除。
    journal.put(
        hash_outside,
        {"task_id": "cloud-out", "dir_id": "ancestor-or-moved", "remote_id": hash_outside},
    )
    # 指向下载根下的普通文件，不是目录，绝不能误删。
    journal.put(
        hash_file,
        {"task_id": "cloud-file", "dir_id": "loose-file-id", "remote_id": hash_file},
    )
    # 即使媒体目录恰是下载根直接子目录，也必须受保护。
    journal.put(
        hash_media,
        {"task_id": "cloud-media", "dir_id": MEDIA_ROOT, "remote_id": hash_media},
    )
    # 与另一个尚未完成导入的任务共用目录：先完成者不得删目录。
    journal.put(
        hash_shared_done,
        {"task_id": "cloud-s1", "dir_id": "dir-shared", "remote_id": hash_shared_done},
    )
    journal.put(
        hash_shared_pending,
        {"task_id": "cloud-s2", "dir_id": "dir-shared", "remote_id": hash_shared_pending},
    )
    fake_client = _DownloadCleanupClient(
        child_entries=[
            {"fileId": "loose-file-id", "fileName": "movie.mp4", "resType": 1},
            {"fileId": MEDIA_ROOT, "fileName": "media", "resType": 2},
            {"fileId": "dir-shared", "fileName": "shared-dir", "resType": 2},
        ]
    )
    completed = [
        SimpleNamespace(id=21, remote_id=hash_outside),
        SimpleNamespace(id=22, remote_id=hash_file),
        SimpleNamespace(id=23, remote_id=hash_media),
        SimpleNamespace(id=24, remote_id=hash_shared_done),
    ]
    monkeypatch.setattr(maintenance_module, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(
        maintenance_module, "_load_completed_download_tasks", lambda _lib_id: tuple(completed)
    )
    monkeypatch.setattr(maintenance_module, "GuangyapanClient", lambda _t: fake_client)

    first = maintenance_module.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert first["deleted_tasks"] == 4
    assert first["deleted_directories"] == 0
    assert fake_client.deleted_dirs == []
    assert list(journal.items()) == [hash_shared_pending]

    # 当共享目录的第二个任务也导入完成后，目录才会被正常清理。
    completed.append(SimpleNamespace(id=25, remote_id=hash_shared_pending))
    second = maintenance_module.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert second["deleted_tasks"] == 1
    assert second["deleted_directories"] == 1
    assert fake_client.deleted_dirs == [["dir-shared"]]
    assert journal.items() == {}


def test_cleanup_imported_downloads_keeps_journal_on_failure_for_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from sakuramedia_guangyapan_provider.journal import OperationJournal

    info_hash = "c" * 40
    library = SimpleNamespace(
        id=7,
        provider_config={
            "refresh_token": "gy.test",
            "media_root_id": MEDIA_ROOT,
            "downloads_root_id": "dl-root",
        },
    )
    journal = OperationJournal(tmp_path, namespace="downloads-7")
    journal.put(
        info_hash,
        {"task_id": "cloud-3", "dir_id": "dir-3", "remote_id": info_hash},
    )
    fake_client = _DownloadCleanupClient(
        child_entries=[{"fileId": "dir-3", "fileName": "C-3", "resType": 2}],
        fail_delete=True,
    )
    monkeypatch.setattr(maintenance_module, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(
        maintenance_module,
        "_load_completed_download_tasks",
        lambda _lib_id: (SimpleNamespace(id=13, remote_id=info_hash),),
    )
    monkeypatch.setattr(maintenance_module, "GuangyapanClient", lambda _t: fake_client)

    failed = maintenance_module.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert failed["failed_tasks"] == 1
    assert info_hash in journal.items()
    assert fake_client.deleted_tasks == []

    fake_client.fail_delete = False
    retried = maintenance_module.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert retried["failed_tasks"] == 0
    assert retried["deleted_tasks"] == 1
    assert retried["deleted_directories"] == 1
    assert fake_client.deleted_tasks == [["cloud-3"]]
    assert journal.items() == {}


def test_cleanup_imported_downloads_aborts_library_on_rate_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from sakuramedia_guangyapan_provider.exceptions import GuangyapanRateLimitError
    from sakuramedia_guangyapan_provider.journal import OperationJournal

    hash_1 = "d" * 40
    hash_2 = "e" * 40
    library = SimpleNamespace(
        id=7,
        provider_config={
            "refresh_token": "gy.test",
            "media_root_id": MEDIA_ROOT,
            "downloads_root_id": "dl-root",
        },
    )
    journal = OperationJournal(tmp_path, namespace="downloads-7")
    journal.put(hash_1, {"task_id": "cloud-1", "dir_id": "dir-1", "remote_id": hash_1})
    journal.put(hash_2, {"task_id": "cloud-2", "dir_id": "dir-2", "remote_id": hash_2})
    fake_client = _DownloadCleanupClient(
        child_entries=[
            {"fileId": "dir-1", "fileName": "D-1", "resType": 2},
            {"fileId": "dir-2", "fileName": "E-2", "resType": 2},
        ],
        fail_delete=GuangyapanRateLimitError("rate limited"),
    )
    tasks = (
        SimpleNamespace(id=31, remote_id=hash_1),
        SimpleNamespace(id=32, remote_id=hash_2),
    )
    monkeypatch.setattr(maintenance_module, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(
        maintenance_module, "_load_completed_download_tasks", lambda _lib_id: tasks
    )
    monkeypatch.setattr(maintenance_module, "GuangyapanClient", lambda _t: fake_client)

    result = maintenance_module.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert result["failed_libraries"] == 1
    assert result["failed_tasks"] == 0
    assert fake_client.events == [("dir", ["dir-1"])]
    assert set(journal.items()) == {hash_1, hash_2}


def test_cleanup_imported_downloads_allows_subsequent_delete_of_non_bt_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from sakuramedia_guangyapan_provider.offline import (
        GuangyapanOfflineDownloadProvider,
    )

    from src.plugins.provider_protocol import DownloadSubmission, LibraryHandle

    class CombinedClient(_DownloadCleanupClient):
        def __init__(self) -> None:
            super().__init__()
            self.tasks: list[dict[str, Any]] = []

        def cloud_resolve(self, url: str) -> dict[str, Any]:
            return {"emuleResInfo": {"fileName": "movie.mp4", "fileSize": 12345}}

        def create_dir(self, name: str, parent_id: str = "", *, fail_if_name_exist: bool = False):
            entry = {"fileId": "dir-ed2k", "fileName": name, "resType": 2}
            self.child_entries.append(entry)
            return {"fileId": "dir-ed2k"}

        def cloud_create_task(self, url: str, *, parent_id: str = "", new_name: str | None = None):
            self.tasks.append({"taskId": "cloud-ed2k", "res": url, "status": 2})
            return {"taskId": "cloud-ed2k"}

        def iter_cloud_tasks(self, **_kwargs):
            yield {"list": list(self.tasks)}

        def cloud_delete_tasks(self, task_ids: list[str]) -> None:
            super().cloud_delete_tasks(task_ids)
            removed = set(task_ids)
            self.tasks = [item for item in self.tasks if item["taskId"] not in removed]

    client = CombinedClient()
    library_handle = LibraryHandle(
        library_id=7,
        provider_key="guangyapan",
        provider_config={
            "refresh_token": "gy.test",
            "media_root_id": MEDIA_ROOT,
            "downloads_root_id": "dl-root",
        },
        account_key="sub",
    )
    provider = GuangyapanOfflineDownloadProvider(
        refresh_token="gy.test",
        downloads_root_id="dl-root",
        library=library_handle,
        data_dir=tmp_path,
        client_factory=lambda _t: client,
    )
    submitted = provider.submit(
        submission=DownloadSubmission(
            "ed2k://|file|movie.mp4|12345|0123456789abcdef0123456789abcdef|/",
            "MOVIE-012345",
            source_kind="ed2k",
            resource_key="ed2k:0123456789abcdef0123456789abcdef:12345",
        )
    )
    assert submitted.remote_id == "cloud-ed2k"

    library = SimpleNamespace(
        id=7,
        provider_config={
            "refresh_token": "gy.test",
            "media_root_id": MEDIA_ROOT,
            "downloads_root_id": "dl-root",
        },
    )
    monkeypatch.setattr(maintenance_module, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(
        maintenance_module,
        "_load_completed_download_tasks",
        lambda _lib_id: (SimpleNamespace(id=51, remote_id=submitted.remote_id),),
    )
    monkeypatch.setattr(maintenance_module, "GuangyapanClient", lambda _t: client)

    cleaned = maintenance_module.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert cleaned["deleted_tasks"] == 1
    assert cleaned["deleted_directories"] == 1

    # 清理移除了 journal 后，宿主再手动删除这条非 BT 下载记录必须正常成功，不得报 invalid_config。
    provider.delete_task(remote_id=submitted.remote_id, delete_files=False)
    provider.delete_task(remote_id=submitted.remote_id, delete_files=True)


def test_has_pending_imported_downloads_skips_db_when_journal_empty(
    monkeypatch, tmp_path
):
    from sakuramedia_guangyapan_provider.journal import OperationJournal

    library = SimpleNamespace(
        id=9,
        provider_config={"downloads_root_id": "dl-root"},
    )
    db_calls = 0

    def fake_load_tasks(_lib_id):
        nonlocal db_calls
        db_calls += 1
        return (SimpleNamespace(id=61, remote_id="hash-61"),)

    monkeypatch.setattr(maintenance_module, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(
        maintenance_module,
        "_load_completed_download_tasks",
        fake_load_tasks,
    )

    # journal 为空时直接返回 False，不触碰数据库。
    assert maintenance_module.has_pending_imported_downloads(data_dir=tmp_path) is False
    assert db_calls == 0

    journal = OperationJournal(tmp_path, namespace="downloads-9")
    journal.put("hash-61", {"task_id": "t-61", "dir_id": "d-61"})
    assert maintenance_module.has_pending_imported_downloads(data_dir=tmp_path) is True
    assert db_calls == 1


def test_cleanup_imported_downloads_reports_staged_progress_and_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from sakuramedia_guangyapan_provider.exceptions import GuangyapanError
    from sakuramedia_guangyapan_provider.journal import OperationJournal

    now = [0.0]

    def tick() -> float:
        now[0] += 3.0
        return now[0]

    monkeypatch.setattr(maintenance_module.time, "monotonic", tick)

    hash_1 = "1" * 40
    hash_2 = "2" * 40
    hash_3 = "3" * 40
    library = SimpleNamespace(
        id=7,
        provider_config={
            "refresh_token": "gy.test",
            "media_root_id": MEDIA_ROOT,
            "downloads_root_id": "dl-root",
        },
    )
    journal = OperationJournal(tmp_path, namespace="downloads-7")
    journal.put(hash_1, {"task_id": "cloud-1", "dir_id": "dir-1", "remote_id": hash_1})
    journal.put(hash_2, {"task_id": "cloud-2", "dir_id": "dir-2", "remote_id": hash_2})
    journal.put(hash_3, {"task_id": "cloud-3", "dir_id": "dir-3", "remote_id": hash_3})

    class PartialFailClient(_DownloadCleanupClient):
        def delete_files_permanently(self, file_ids: list[str]) -> None:
            if file_ids == ["dir-2"]:
                raise GuangyapanError("temporary failure")
            super().delete_files_permanently(file_ids)

    fake_client = PartialFailClient(
        child_entries=[
            {"fileId": "dir-1", "fileName": "D-1", "resType": 2},
            {"fileId": "dir-2", "fileName": "D-2", "resType": 2},
            {"fileId": "dir-3", "fileName": "D-3", "resType": 2},
        ]
    )
    tasks = (
        SimpleNamespace(id=71, remote_id=hash_1),
        SimpleNamespace(id=72, remote_id=hash_2),
        SimpleNamespace(id=73, remote_id=hash_3),
    )
    monkeypatch.setattr(maintenance_module, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(
        maintenance_module, "_load_completed_download_tasks", lambda _lib_id: tasks
    )
    monkeypatch.setattr(maintenance_module, "GuangyapanClient", lambda _t: fake_client)

    reporter = FakeReporter()
    result = maintenance_module.cleanup_imported_downloads(reporter, {}, data_dir=tmp_path)

    assert result["checked_tasks"] == 3
    assert result["deleted_tasks"] == 2
    assert result["deleted_directories"] == 2
    assert result["failed_tasks"] == 1

    stage1 = [p for p in reporter.payloads if "阶段 1/2 · 扫描下载目录" in p["text"]]
    assert [(p["current"], p["total"]) for p in stage1] == [(0, 0), (3, 3)]
    assert "正在读取下载根目录" in stage1[0]["text"]
    assert "已发现 3 个子目录" in stage1[-1]["text"]

    stage2 = [p for p in reporter.payloads if "阶段 2/2 · 清理已导入任务" in p["text"]]
    assert [(p["current"], p["total"]) for p in stage2] == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert "已清理 2" in stage2[-1]["text"]
    assert "失败 1" in stage2[-1]["text"]
    assert stage2[-1]["summary_patch"] == result

    final_payload = reporter.payloads[-1]
    assert final_payload["current"] == 3
    assert final_payload["total"] == 3
    assert final_payload["force"] is True
    assert "失败 1 个" in final_payload["text"]


def test_cleanup_imported_downloads_reports_remaining_count_on_rate_limit_abort(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from sakuramedia_guangyapan_provider.exceptions import GuangyapanRateLimitError
    from sakuramedia_guangyapan_provider.journal import OperationJournal

    hash_1 = "a" * 40
    hash_2 = "b" * 40
    library = SimpleNamespace(
        id=7,
        provider_config={
            "refresh_token": "gy.test",
            "media_root_id": MEDIA_ROOT,
            "downloads_root_id": "dl-root",
        },
    )
    journal = OperationJournal(tmp_path, namespace="downloads-7")
    journal.put(hash_1, {"task_id": "cloud-1", "dir_id": "dir-1", "remote_id": hash_1})
    journal.put(hash_2, {"task_id": "cloud-2", "dir_id": "dir-2", "remote_id": hash_2})

    class RateLimitOnSecondClient(_DownloadCleanupClient):
        def delete_files_permanently(self, file_ids: list[str]) -> None:
            if file_ids == ["dir-2"]:
                raise GuangyapanRateLimitError("rate limited")
            super().delete_files_permanently(file_ids)

    fake_client = RateLimitOnSecondClient(
        child_entries=[
            {"fileId": "dir-1", "fileName": "A-1", "resType": 2},
            {"fileId": "dir-2", "fileName": "B-2", "resType": 2},
        ]
    )
    tasks = (
        SimpleNamespace(id=81, remote_id=hash_1),
        SimpleNamespace(id=82, remote_id=hash_2),
    )
    monkeypatch.setattr(maintenance_module, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(
        maintenance_module, "_load_completed_download_tasks", lambda _lib_id: tasks
    )
    monkeypatch.setattr(maintenance_module, "GuangyapanClient", lambda _t: fake_client)

    reporter = FakeReporter()
    result = maintenance_module.cleanup_imported_downloads(reporter, {}, data_dir=tmp_path)

    assert result["deleted_tasks"] == 1
    assert result["failed_libraries"] == 1
    final_payload = reporter.payloads[-1]
    assert final_payload["current"] == 1
    assert final_payload["total"] == 2
    assert "未处理 1 个" in final_payload["text"]
    assert "失败媒体库 1 个" in final_payload["text"]
