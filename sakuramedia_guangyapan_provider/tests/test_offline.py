"""离线下载（云添加）组件的单测：状态映射、幂等、0 字节窗口、删除语义。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sakuramedia_guangyapan_provider.exceptions import (
    GuangyapanCloudFileViolation,
    GuangyapanCloudResourceNotFound,
)
from sakuramedia_guangyapan_provider.offline import (
    GuangyapanOfflineDownloadComponent,
    GuangyapanOfflineDownloadProvider,
)
from sakuramedia_guangyapan_provider import offline as offline_module

from src.plugins.provider_protocol import (
    DownloadClientHandle,
    DownloadSubmission,
    LibraryHandle,
    ProviderOperationError,
)

DOWNLOADS_ROOT = "500"
HASH_A = "a" * 40
HASH_B = "b" * 40
HASH_C = "c" * 40


def _library(*, downloads_root_id: str = DOWNLOADS_ROOT) -> LibraryHandle:
    config: dict[str, Any] = {"refresh_token": "gy.test", "media_root_id": "100"}
    if downloads_root_id:
        config["downloads_root_id"] = downloads_root_id
    return LibraryHandle(
        library_id=7,
        provider_key="guangyapan",
        provider_config=config,
        account_key="sub",
    )


class FakeClient:
    """只实现被测代码真正调用的接口，行为照 endpoints.md §7 的实测结论。"""

    def __init__(self) -> None:
        self.tree: dict[str, list[dict[str, Any]]] = {DOWNLOADS_ROOT: []}
        self.resolved: list[str] = []
        self.uploaded_torrents: list[bytes] = []
        self.created_tasks: list[dict[str, Any]] = []
        self.deleted_task_ids: list[str] = []
        self.permanent_deletes: list[list[str]] = []
        self.tasks: list[dict[str, Any]] = []
        self.task_id_queries: list[list[str]] = []
        self.bt_res_info: dict[str, Any] = {}
        self.emule_res_info: dict[str, Any] = {}
        self.url_res_info: dict[str, Any] = {}
        self.membership = 2
        self.resolve_error: Exception | None = None
        self._next_id = 1000
        self._next_task = 1

    # --- 生命周期
    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    # --- 账号 / 目录
    def assets(self) -> dict[str, Any]:
        return {"vipStatus": self.membership, "vipLeftTime": 86400 * 30}

    def list_files(self, *, parent_id: str = "", page: int = 0, page_size: int = 100, **_kwargs):
        if parent_id == "*":
            items = []
            for current_parent, entries in self.tree.items():
                for entry in entries:
                    item = dict(entry)
                    item.setdefault("parentId", current_parent)
                    items.append(item)
            return items[page * page_size : (page + 1) * page_size], len(items)
        items = list(self.tree.get(parent_id, []))
        return items[page * page_size : (page + 1) * page_size], len(items)

    def all_entries(self, *, parent_id: str = "", page_size: int = 1000):
        items, _total = self.list_files(parent_id=parent_id, page=0, page_size=page_size)
        return iter(items)

    def create_dir(self, name: str, parent_id: str = "", *, fail_if_name_exist: bool = False):
        for item in self.tree.get(parent_id, []):
            if item["resType"] == 2 and item["fileName"] == name:
                return {"fileId": item["fileId"], "already_exists": True}
        self._next_id += 1
        file_id = str(self._next_id)
        self.tree.setdefault(parent_id, []).append(
            {"fileId": file_id, "fileName": name, "resType": 2}
        )
        return {"fileId": file_id}

    def add_file(self, parent_id: str, *, name: str, size: int | None) -> None:
        self._next_id += 1
        self.tree.setdefault(parent_id, []).append(
            {"fileId": str(self._next_id), "fileName": name, "resType": 1, "fileSize": size}
        )

    # --- 云添加
    def cloud_resolve(self, url: str) -> dict[str, Any]:
        self.resolved.append(url)
        if self.resolve_error is not None:
            raise self.resolve_error
        if url.lower().startswith("ed2k://"):
            return {"emuleResInfo": dict(self.emule_res_info), "url": url}
        if url.lower().startswith(("http://", "https://")):
            return {"urlResInfo": dict(self.url_res_info), "url": url}
        return {"btResInfo": dict(self.bt_res_info), "url": url}

    def cloud_resolve_torrent(self, payload: bytes, **_kwargs) -> dict[str, Any]:
        self.uploaded_torrents.append(payload)
        return {"btResInfo": dict(self.bt_res_info)}

    def cloud_create_task(
        self,
        url: str,
        *,
        parent_id: str = "",
        new_name: str | None = None,
        file_indexes: tuple[int, ...] | None = None,
    ):
        self._next_task += 1
        task_id = f"task-{self._next_task}"
        entry: dict[str, Any] = {"url": url, "parent_id": parent_id, "new_name": new_name}
        if file_indexes is not None:
            entry["file_indexes"] = list(file_indexes)
        self.created_tasks.append(entry)
        return {"taskId": task_id}

    def cloud_tasks(self, *, task_ids: list[str] | None = None, **_kwargs) -> dict[str, Any]:
        if task_ids is not None:
            self.task_id_queries.append(list(task_ids))
        tasks = [dict(item) for item in self.tasks]
        if task_ids is not None:
            tasks = [item for item in tasks if str(item.get("taskId")) in set(task_ids)]
        return {"list": tasks}

    def iter_cloud_tasks(self, *, task_ids: list[str] | None = None, **_kwargs):
        yield self.cloud_tasks(task_ids=task_ids)

    def cloud_delete_tasks(self, task_ids: list[str]) -> None:
        self.deleted_task_ids.extend(task_ids)

    def delete_files(self, file_ids: list[str]) -> str:
        self.permanent_deletes.append(list(file_ids))
        for file_id in file_ids:
            for items in self.tree.values():
                items[:] = [item for item in items if item["fileId"] != file_id]
        return "task-delete"

    def delete_files_permanently(self, file_ids: list[str]) -> None:
        # 实测是两步：普通 ID → 回收站，再对同一 ID 删一次
        self.delete_files(list(file_ids))
        self.delete_files(list(file_ids))

    def wait_task(self, task_id: str, **_kwargs) -> None:
        return None


def _provider(tmp_path: Path, client: FakeClient, *, downloads_root_id: str = DOWNLOADS_ROOT):
    return GuangyapanOfflineDownloadProvider(
        refresh_token="gy.test",
        downloads_root_id=downloads_root_id,
        library=_library(downloads_root_id=downloads_root_id),
        data_dir=tmp_path / "plugin-data",
        client_factory=lambda _token: client,
    )


def test_submit_magnet_creates_task_directory_and_is_idempotent(tmp_path: Path) -> None:
    assert GuangyapanOfflineDownloadComponent.supported_source_kinds == {
        "magnet",
        "torrent",
        "ed2k",
        "http",
    }
    client = FakeClient()
    client.bt_res_info = {"infoHash": HASH_A.upper(), "fileName": "ABC-123.mkv", "fileSize": 99}
    provider = _provider(tmp_path, client)
    submission = DownloadSubmission(
        source_uri=f"magnet:?xt=urn:btih:{HASH_A.upper()}", display_name="ABC-123-ab12cd"
    )

    first = provider.submit(submission=submission)

    assert first.remote_id == HASH_A
    assert first.state == "queued"
    assert first.completed_source_ref is None
    assert client.created_tasks == [
        {"url": f"magnet:?xt=urn:btih:{HASH_A}", "parent_id": "1001", "new_name": None}
    ]
    assert [item["fileName"] for item in client.tree[DOWNLOADS_ROOT]] == ["ABC-123-ab12cd"]

    second = provider.submit(submission=submission)

    assert second.remote_id == HASH_A
    # 重试不能再建目录、也不能再建任务
    assert len(client.created_tasks) == 1
    assert len(client.tree[DOWNLOADS_ROOT]) == 1


def test_submit_sanitises_display_name(tmp_path: Path) -> None:
    client = FakeClient()
    client.bt_res_info = {"infoHash": HASH_A, "fileName": "a.mkv", "fileSize": 1}
    provider = _provider(tmp_path, client)

    provider.submit(
        submission=DownloadSubmission(
            source_uri=f"magnet:?xt=urn:btih:{HASH_A}", display_name="ABC/123: bad*name"
        )
    )

    assert [item["fileName"] for item in client.tree[DOWNLOADS_ROOT]] == ["ABC 123 bad name"]


def test_submit_long_display_name_preserves_hash_suffix(tmp_path: Path) -> None:
    client = FakeClient()
    provider = _provider(tmp_path, client)
    long_prefix = "L" * 140

    client.bt_res_info = {"infoHash": HASH_A, "fileName": "a.mkv", "fileSize": 1}
    provider.submit(
        submission=DownloadSubmission(
            source_uri=f"magnet:?xt=urn:btih:{HASH_A}",
            display_name=f"{long_prefix}-{HASH_A[:6]}",
        )
    )
    client.bt_res_info = {"infoHash": HASH_B, "fileName": "b.mkv", "fileSize": 1}
    provider.submit(
        submission=DownloadSubmission(
            source_uri=f"magnet:?xt=urn:btih:{HASH_B}",
            display_name=f"{long_prefix}-{HASH_B[:6]}",
        )
    )

    names = [item["fileName"] for item in client.tree[DOWNLOADS_ROOT]]
    assert len(names) == 2
    assert all(len(name) <= 120 for name in names)
    assert names[0].endswith(f"-{HASH_A[:6]}")
    assert names[1].endswith(f"-{HASH_B[:6]}")
    assert client.created_tasks[0]["parent_id"] != client.created_tasks[1]["parent_id"]


def test_submit_http_torrent_link_uploads_seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient()
    client.bt_res_info = {"infoHash": HASH_B, "fileName": "b.mkv", "fileSize": 5}
    monkeypatch.setattr(offline_module, "_fetch_torrent", lambda _url: ("torrent", b"seed-bytes"))
    provider = _provider(tmp_path, client)

    task = provider.submit(
        submission=DownloadSubmission(
            source_uri="https://indexer.example/download/1",
            display_name="B-000001",
            source_kind="torrent",
        )
    )

    assert client.uploaded_torrents == [b"seed-bytes"]
    assert task.remote_id == HASH_B
    assert client.created_tasks[0]["url"] == f"magnet:?xt=urn:btih:{HASH_B}"


def test_submit_http_link_redirected_to_magnet_skips_torrent_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient()
    client.bt_res_info = {"infoHash": HASH_C, "fileName": "c.mkv", "fileSize": 5}
    magnet = f"magnet:?xt=urn:btih:{HASH_C}"
    monkeypatch.setattr(offline_module, "_fetch_torrent", lambda _url: ("magnet", magnet))
    provider = _provider(tmp_path, client)

    provider.submit(
        submission=DownloadSubmission(
            source_uri="https://indexer.example/2",
            display_name="C-1",
            source_kind="torrent",
        )
    )

    assert client.uploaded_torrents == []
    assert client.resolved == [magnet]
    assert client.created_tasks[0]["url"] == magnet


@pytest.mark.parametrize(
    ("source_kind", "source_uri", "resource_key", "info_key", "file_name"),
    [
        (
            "ed2k",
            "ed2k://|file|movie.mp4|12345|0123456789abcdef0123456789abcdef|/",
            "ed2k:0123456789abcdef0123456789abcdef:12345",
            "emule_res_info",
            "movie.mp4",
        ),
        (
            "http",
            "https://cdn.example/movie.mp4?token=secret",
            "http:abc123",
            "url_res_info",
            "movie.mp4",
        ),
    ],
)
def test_submit_ed2k_and_http_uses_raw_uri(
    tmp_path: Path,
    source_kind: str,
    source_uri: str,
    resource_key: str,
    info_key: str,
    file_name: str,
) -> None:
    client = FakeClient()
    setattr(client, info_key, {"fileName": file_name, "fileSize": 12345})
    provider = _provider(tmp_path, client)

    task = provider.submit(
        submission=DownloadSubmission(
            source_uri,
            "ABC-123-ab12cd",
            source_kind=source_kind,
            resource_key=resource_key,
        )
    )

    assert client.resolved == [source_uri]
    assert client.created_tasks[0]["url"] == source_uri
    assert task.remote_id == "task-2"
    assert [item["fileName"] for item in client.tree[DOWNLOADS_ROOT]] == [
        "ABC-123-ab12cd"
    ]


def test_delete_non_bt_task_uses_recorded_task_id(tmp_path: Path) -> None:
    client = FakeClient()
    client.emule_res_info = {"fileName": "movie.mp4", "fileSize": 12345}
    provider = _provider(tmp_path, client)
    source = "ed2k://|file|movie.mp4|12345|0123456789abcdef0123456789abcdef|/"
    task = provider.submit(
        submission=DownloadSubmission(
            source,
            "ABC-123-ab12cd",
            source_kind="ed2k",
            resource_key="ed2k:0123456789abcdef0123456789abcdef:12345",
        )
    )

    provider.delete_task(remote_id=task.remote_id, delete_files=True)

    assert client.deleted_task_ids == ["task-2"]


def test_submit_rejects_invalid_magnet_and_bt_not_found(tmp_path: Path) -> None:
    provider = _provider(tmp_path, FakeClient())

    with pytest.raises(ProviderOperationError) as invalid:
        provider.submit(
            submission=DownloadSubmission(source_uri="magnet:?xt=urn:btih:zzz", display_name="x")
        )
    assert invalid.value.code == "invalid_config"

    client = FakeClient()
    client.resolve_error = GuangyapanCloudResourceNotFound("BT文件不存在")
    provider = _provider(tmp_path, client)
    with pytest.raises(ProviderOperationError) as missing:
        provider.submit(
            submission=DownloadSubmission(
                source_uri=f"magnet:?xt=urn:btih:{HASH_A}", display_name="x"
            )
        )
    assert missing.value.code == "source_not_found"
    assert "BT" in missing.value.safe_message


def test_list_tasks_maps_status_and_postpones_completion(tmp_path: Path) -> None:
    client = FakeClient()
    client.bt_res_info = {"infoHash": HASH_A, "fileName": "a.mkv", "fileSize": 9}
    provider = _provider(tmp_path, client)
    provider.submit(
        submission=DownloadSubmission(
            source_uri=f"magnet:?xt=urn:btih:{HASH_A}", display_name="A-1"
        )
    )
    directory_id = client.created_tasks[0]["parent_id"]
    client.tasks = [
        {"taskId": "task-2", "fileName": "A-1", "status": 2, "progress": 23},
        {"taskId": "not-ours", "fileName": "用户自己加的", "status": 1},
    ]

    postponed = provider.list_tasks()

    assert [task.remote_id for task in postponed] == [HASH_A]
    assert postponed[0].state == "downloading"
    assert postponed[0].completed_source_ref is None

    client.add_file(directory_id, name="a.mkv", size=9)
    completed = provider.list_tasks()

    assert completed[0].state == "completed"
    assert completed[0].progress == pytest.approx(0.23)
    assert completed[0].completed_source_ref == {
        "v": 1,
        "kind": "guangyapan_dir",
        "file_id": directory_id,
        "name": "A-1",
    }


def test_list_tasks_maps_failed_and_partial_states(tmp_path: Path) -> None:
    client = FakeClient()
    client.bt_res_info = {"infoHash": HASH_A, "fileName": "a.mkv", "fileSize": 9}
    provider = _provider(tmp_path, client)
    provider.submit(
        submission=DownloadSubmission(source_uri=f"magnet:?xt=urn:btih:{HASH_A}", display_name="A-1")
    )
    directory_id = client.created_tasks[0]["parent_id"]
    client.add_file(directory_id, name="a.mkv", size=9)

    for status, expected in ((0, "queued"), (1, "downloading"), (3, "failed"), (4, "failed"), (5, "completed")):
        client.tasks = [{"taskId": "task-2", "fileName": "A-1", "status": status}]
        task = provider.list_tasks()[0]
        assert task.state == expected, status


def test_list_tasks_queries_all_managed_task_ids(tmp_path: Path) -> None:
    client = FakeClient()
    provider = _provider(tmp_path, client)
    for index in range(75):
        info_hash = f"{index:040x}"
        task_id = f"task-{index}"
        directory_id = f"dir-{index}"
        provider._journal.put(  # noqa: SLF001 - test seeds the provider ledger directly
            info_hash,
            {
                "task_id": task_id,
                "dir_id": directory_id,
                "dir_name": f"download-{index}",
            },
        )
        client.tree.setdefault(directory_id, []).append(
            {
                "fileId": f"file-{index}",
                "fileName": f"file-{index}.mkv",
                "resType": 1,
                "fileSize": 1,
            }
        )
        client.tasks.append(
            {"taskId": task_id, "fileName": f"download-{index}", "status": 1}
        )

    tasks = provider.list_tasks()

    assert len(tasks) == 75
    assert len(client.task_id_queries) == 1
    assert len(client.task_id_queries[0]) == 75


def test_list_tasks_waits_for_nested_zero_byte_file(tmp_path: Path) -> None:
    client = FakeClient()
    client.bt_res_info = {"infoHash": HASH_A, "fileName": "a.mkv", "fileSize": 9}
    provider = _provider(tmp_path, client)
    provider.submit(
        submission=DownloadSubmission(
            source_uri=f"magnet:?xt=urn:btih:{HASH_A}", display_name="A-1"
        )
    )
    root_id = client.created_tasks[0]["parent_id"]
    child = client.create_dir("sub", root_id)
    client.add_file(child["fileId"], name="a.mkv", size=0)
    client.tasks = [{"taskId": "task-2", "fileName": "A-1", "status": 2}]

    assert provider.list_tasks()[0].state == "downloading"

    client.tree[child["fileId"]][0]["fileSize"] = 9
    assert provider.list_tasks()[0].state == "completed"


def test_delete_task_removes_record_and_files(tmp_path: Path) -> None:
    client = FakeClient()
    client.bt_res_info = {"infoHash": HASH_A, "fileName": "a.mkv", "fileSize": 9}
    provider = _provider(tmp_path, client)
    provider.submit(
        submission=DownloadSubmission(source_uri=f"magnet:?xt=urn:btih:{HASH_A}", display_name="A-1")
    )
    directory_id = client.created_tasks[0]["parent_id"]
    client.tasks = [{"taskId": "task-2", "fileName": "A-1", "status": 1}]

    provider.delete_task(remote_id=HASH_A, delete_files=True)

    assert client.deleted_task_ids == ["task-2"]
    assert client.permanent_deletes == [[directory_id], [directory_id]]
    # 记录清掉后这个任务不再上报
    client.tasks = []
    assert provider.list_tasks() == ()


def test_delete_task_without_record_is_noop(tmp_path: Path) -> None:
    client = FakeClient()
    provider = _provider(tmp_path, client)

    provider.delete_task(remote_id=HASH_B, delete_files=True)
    # 已被清理移出 journal 的非 BT task_id 删除应幂等成功。
    provider.delete_task(remote_id="task-cleaned", delete_files=False)

    assert client.deleted_task_ids == []
    assert client.permanent_deletes == []

    # journal 丢失但云端仍存在该非 BT task_id 时，应按 taskId 兜底删除。
    client.tasks = [{"taskId": "task-leftover", "fileName": "movie.mp4", "status": 2}]
    provider.delete_task(remote_id="task-leftover", delete_files=False)
    assert client.deleted_task_ids == ["task-leftover"]

    with pytest.raises(ProviderOperationError) as excinfo:
        provider.delete_task(remote_id="   ", delete_files=False)
    assert excinfo.value.code == "invalid_config"


def test_delete_task_never_deletes_root_media_outside_or_shared_dir(
    tmp_path: Path,
) -> None:
    client = FakeClient()
    provider = _provider(tmp_path, client)
    client.tree[DOWNLOADS_ROOT] = [
        {"fileId": "100", "fileName": "media", "resType": 2},
        {"fileId": "loose-file", "fileName": "movie.mp4", "resType": 1},
        {"fileId": "dir-shared", "fileName": "shared", "resType": 2},
    ]
    provider._journal.put(
        HASH_A,
        {"task_id": "t-root", "dir_id": DOWNLOADS_ROOT, "remote_id": HASH_A},
    )
    provider._journal.put(
        HASH_B,
        {"task_id": "t-media", "dir_id": "100", "remote_id": HASH_B},
    )
    provider._journal.put(
        HASH_C,
        {"task_id": "t-outside", "dir_id": "outside-dir", "remote_id": HASH_C},
    )
    hash_file = "d" * 40
    hash_s1 = "e" * 40
    hash_s2 = "f" * 40
    provider._journal.put(
        hash_file,
        {"task_id": "t-file", "dir_id": "loose-file", "remote_id": hash_file},
    )
    provider._journal.put(
        hash_s1,
        {"task_id": "t-s1", "dir_id": "dir-shared", "remote_id": hash_s1},
    )
    provider._journal.put(
        hash_s2,
        {"task_id": "t-s2", "dir_id": "dir-shared", "remote_id": hash_s2},
    )

    for remote_id in (HASH_A, HASH_B, HASH_C, hash_file, hash_s1):
        provider.delete_task(remote_id=remote_id, delete_files=True)

    assert client.permanent_deletes == []

    # 另一个共用任务也删除后，共享目录才允许删除。
    provider.delete_task(remote_id=hash_s2, delete_files=True)
    assert client.permanent_deletes == [["dir-shared"], ["dir-shared"]]


def test_component_requires_downloads_root_and_reports_membership(tmp_path: Path) -> None:
    client = FakeClient()
    component = GuangyapanOfflineDownloadComponent(
        data_dir=tmp_path / "plugin-data", client_factory=lambda _token: client
    )

    with pytest.raises(ProviderOperationError) as excinfo:
        component.build(
            client=DownloadClientHandle(
                client_id=1, library=_library(downloads_root_id=""), provider_config={}
            )
        )
    assert excinfo.value.code == "invalid_config"
    assert "下载目录" in excinfo.value.safe_message

    provider = component.build(
        client=DownloadClientHandle(client_id=1, library=_library(), provider_config={})
    )
    assert isinstance(provider, GuangyapanOfflineDownloadProvider)

    report = component.test_client(submitted_config={}, library=_library())
    assert report.status == "ok"
    assert "会员" in report.checks[0].message

    client.membership = 1
    assert "非会员" in component.test_client(submitted_config={}, library=_library()).checks[0].message


def test_submit_maps_cloud_create_task_quota_space_and_rate_limit_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    from sakuramedia_guangyapan_provider.exceptions import (
        GuangyapanCloudQuotaExceeded,
        GuangyapanRateLimitError,
        GuangyapanSpaceFullError,
    )

    fixed_now = datetime(2026, 12, 10, 7, 30, tzinfo=timezone.utc)  # 15:30 CST
    assert offline_module._next_cst_midnight_utc(fixed_now) == datetime(
        2026, 12, 10, 16, 0, tzinfo=timezone.utc
    )

    client = FakeClient()
    provider = GuangyapanOfflineDownloadProvider(
        library=_library(),
        refresh_token="gy.test",
        downloads_root_id=DOWNLOADS_ROOT,
        data_dir=tmp_path / "plugin-data",
        client_factory=lambda _token: client,
    )

    def raise_quota(*_args, **_kwargs):
        raise GuangyapanCloudQuotaExceeded("daily limit")

    monkeypatch.setattr(client, "cloud_create_task", raise_quota)
    with pytest.raises(ProviderOperationError) as quota_err:
        provider.submit(
            submission=DownloadSubmission(f"magnet:?xt=urn:btih:{HASH_A}", "movie")
        )
    assert quota_err.value.code == "quota_exceeded"
    assert quota_err.value.retryable is False
    assert quota_err.value.reset_at is not None

    def raise_space(*_args, **_kwargs):
        raise GuangyapanSpaceFullError("disk full")

    monkeypatch.setattr(client, "cloud_create_task", raise_space)
    with pytest.raises(ProviderOperationError) as space_err:
        provider.submit(
            submission=DownloadSubmission(f"magnet:?xt=urn:btih:{HASH_B}", "movie")
        )
    assert space_err.value.code == "quota_exceeded"
    assert space_err.value.reset_at is None

    def raise_rate_limit(*_args, **_kwargs):
        raise GuangyapanRateLimitError("rate limited")

    monkeypatch.setattr(client, "cloud_create_task", raise_rate_limit)
    with pytest.raises(ProviderOperationError) as rate_err:
        provider.submit(
            submission=DownloadSubmission(f"magnet:?xt=urn:btih:{HASH_C}", "movie")
        )
    assert rate_err.value.code == "unavailable"
    assert rate_err.value.retryable is True


def test_submit_magnet_filters_excluded_bt_subfiles(tmp_path: Path) -> None:
    client = FakeClient()
    client.bt_res_info = {
        "infoHash": HASH_A,
        "fileName": "MIDD-235_LTX",
        "fileSize": 6553141360,
        "subfiles": [
            {
                "fileName": "ads",
                "isDir": True,
                "subfiles": [
                    {"fileName": "ad0.htm", "fileSize": 100},
                    {"fileName": "ad1.mp4", "fileIndex": 1, "fileSize": 200},
                ],
            },
            {"fileName": "MIDD-235_LTX.mp4", "fileIndex": 63, "fileSize": 6553141360},
        ],
        "excludeIndices": [0, 1],
    }
    provider = _provider(tmp_path, client)

    provider.submit(
        submission=DownloadSubmission(
            source_uri=f"magnet:?xt=urn:btih:{HASH_A}", display_name="MIDD-235"
        )
    )

    assert client.created_tasks[0]["file_indexes"] == [63]

    # 如果所有子文件都被排除，不传空 fileIndexes，回退由服务端处理。
    client.bt_res_info = {
        "infoHash": HASH_B,
        "fileName": "ALL-EXCLUDED",
        "fileSize": 100,
        "subfiles": [{"fileName": "ad0.htm", "fileSize": 100}],
        "excludeIndices": [0],
    }
    provider.submit(
        submission=DownloadSubmission(
            source_uri=f"magnet:?xt=urn:btih:{HASH_B}", display_name="ALL-EXCLUDED"
        )
    )

    assert "file_indexes" not in client.created_tasks[1]


def test_submit_maps_file_violation_to_source_blacklisted_and_cleans_only_new_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient()
    client.bt_res_info = {"infoHash": HASH_A, "fileName": "a.mkv", "fileSize": 9}
    provider = _provider(tmp_path, client)

    def raise_violation(*_args, **_kwargs):
        raise GuangyapanCloudFileViolation("文件违规")

    monkeypatch.setattr(client, "cloud_create_task", raise_violation)

    with pytest.raises(ProviderOperationError) as err:
        provider.submit(
            submission=DownloadSubmission(
                source_uri=f"magnet:?xt=urn:btih:{HASH_A}", display_name="MIDD-235"
            )
        )
    assert err.value.code == "source_blacklisted"
    assert err.value.retryable is False
    # 新建空目录应被清理，不留孤儿目录。
    assert client.tree[DOWNLOADS_ROOT] == []
    assert len(client.permanent_deletes) == 2

    # 已存在的同名目录不能被误删。
    existing_dir = client.create_dir("EXISTING-DIR", DOWNLOADS_ROOT)
    client.permanent_deletes.clear()
    client.bt_res_info = {"infoHash": HASH_B, "fileName": "b.mkv", "fileSize": 9}
    with pytest.raises(ProviderOperationError) as existing_err:
        provider.submit(
            submission=DownloadSubmission(
                source_uri=f"magnet:?xt=urn:btih:{HASH_B}", display_name="EXISTING-DIR"
            )
        )
    assert existing_err.value.code == "source_blacklisted"
    assert [item["fileId"] for item in client.tree[DOWNLOADS_ROOT]] == [existing_dir["fileId"]]
    assert client.permanent_deletes == []


def test_list_tasks_ignores_zero_byte_non_video_files(tmp_path: Path) -> None:
    client = FakeClient()
    client.bt_res_info = {"infoHash": HASH_A, "fileName": "FC2-2709112", "fileSize": 3000}
    provider = _provider(tmp_path, client)
    provider.submit(
        submission=DownloadSubmission(
            source_uri=f"magnet:?xt=urn:btih:{HASH_A}", display_name="FC2-2709112"
        )
    )
    root_id = client.created_tasks[0]["parent_id"]
    child = client.create_dir("sub", root_id)
    client.add_file(child["fileId"], name="movie.mp4", size=3000)
    client.add_file(child["fileId"], name="promo.txt", size=None)
    client.tasks = [{"taskId": "task-2", "fileName": "FC2-2709112", "status": 2}]

    assert provider.list_tasks()[0].state == "completed"


def test_list_tasks_checks_dirs_recursively_without_full_snapshot(tmp_path: Path) -> None:
    seen_parents: list[str] = []

    class NoWildcardClient(FakeClient):
        def list_files(self, *, parent_id: str = "", page: int = 0, page_size: int = 100, **_kwargs):
            seen_parents.append(parent_id)
            assert parent_id != "*"
            return super().list_files(parent_id=parent_id, page=page, page_size=page_size)

    client = NoWildcardClient()
    client.bt_res_info = {"infoHash": HASH_A, "fileName": "movie.mp4", "fileSize": 9}
    provider = _provider(tmp_path, client)
    provider.submit(
        submission=DownloadSubmission(
            source_uri=f"magnet:?xt=urn:btih:{HASH_A}", display_name="A-1"
        )
    )
    root_id = client.created_tasks[0]["parent_id"]
    for i in range(105):
        client.add_file(root_id, name=f"ad-{i}.txt", size=0)
    sub = client.create_dir("sub", root_id)
    client.add_file(sub["fileId"], name="movie.mp4", size=9)
    client.tasks = [{"taskId": "task-2", "fileName": "A-1", "status": 2}]

    tasks = provider.list_tasks()
    assert tasks[0].state == "completed"
    assert "*" not in seen_parents
    assert root_id in seen_parents and sub["fileId"] in seen_parents


def test_list_tasks_persists_ready_verified_and_drains_without_reverting(tmp_path: Path) -> None:
    offline_module._READY_CHECK_CURSORS.clear()  # noqa: SLF001
    queried_dirs: list[str] = []

    class TrackingClient(FakeClient):
        def list_files(self, *, parent_id: str = "", page: int = 0, page_size: int = 100, **_kwargs):
            queried_dirs.append(parent_id)
            return super().list_files(parent_id=parent_id, page=page, page_size=page_size)

    client = TrackingClient()
    provider = _provider(tmp_path, client)
    for index in range(35):
        info_hash = f"{index:040x}"
        task_id = f"task-{index}"
        directory_id = f"dir-{index:02d}"
        provider._journal.put(  # noqa: SLF001 - test seeds the provider ledger directly
            info_hash,
            {"task_id": task_id, "dir_id": directory_id, "dir_name": f"d-{index}"},
        )
        client.add_file(directory_id, name=f"m-{index}.mp4", size=100)
        client.tasks.append({"taskId": task_id, "fileName": f"d-{index}", "status": 2})

    first_round = provider.list_tasks()
    assert len(set(queried_dirs)) == 30
    assert sum(1 for task in first_round if task.state == "completed") == 30

    # 模拟已就绪目录随后被移空，第二轮仍应保持 completed 且只查剩余 5 个未验证目录
    for verified_dir in set(queried_dirs):
        client.tree[verified_dir] = []
    queried_dirs.clear()
    second_round = provider.list_tasks()
    assert len(set(queried_dirs)) == 5
    assert sum(1 for task in second_round if task.state == "completed") == 35

    # 第三轮全部已持久化 ready_verified，零 API 查目录且全部保持 completed
    queried_dirs.clear()
    third_round = provider.list_tasks()
    assert queried_dirs == []
    assert sum(1 for task in third_round if task.state == "completed") == 35


def test_list_tasks_rotates_unready_dirs_deterministically_without_starvation(
    tmp_path: Path,
) -> None:
    offline_module._READY_CHECK_CURSORS.clear()  # noqa: SLF001
    queried_dirs: list[str] = []

    class TrackingClient(FakeClient):
        def list_files(self, *, parent_id: str = "", page: int = 0, page_size: int = 100, **_kwargs):
            queried_dirs.append(parent_id)
            return super().list_files(parent_id=parent_id, page=page, page_size=page_size)

    client = TrackingClient()
    provider = _provider(tmp_path, client)
    for index in range(35):
        info_hash = f"{index:040x}"
        task_id = f"task-{index}"
        directory_id = f"dir-{index:02d}"
        provider._journal.put(  # noqa: SLF001
            info_hash,
            {"task_id": task_id, "dir_id": directory_id, "dir_name": f"d-{index}"},
        )
        client.tasks.append({"taskId": task_id, "fileName": f"d-{index}", "status": 2})

    provider.list_tasks()
    first_checked = set(queried_dirs)
    assert len(first_checked) == 30

    queried_dirs.clear()
    provider.list_tasks()
    second_checked = set(queried_dirs)
    assert len(second_checked) == 30
    assert len(first_checked | second_checked) == 35


def test_list_tasks_isolates_dir_error_early_exits_zero_video_and_caps_dir_requests(
    tmp_path: Path,
) -> None:
    from sakuramedia_guangyapan_provider.exceptions import GuangyapanRequestError

    queried: list[str] = []

    class FaultyDirClient(FakeClient):
        def list_files(self, *, parent_id: str = "", page: int = 0, page_size: int = 100, **_kwargs):
            queried.append(parent_id)
            if parent_id == "dir-bad":
                raise GuangyapanRequestError("transient error")
            return super().list_files(parent_id=parent_id, page=page, page_size=page_size)

    client = FaultyDirClient()
    provider = _provider(tmp_path, client)
    # 1) 单目录报错不影响同轮其他已完成任务
    provider._journal.put(HASH_A, {"task_id": "t-bad", "dir_id": "dir-bad", "dir_name": "bad"})  # noqa: SLF001
    provider._journal.put(HASH_B, {"task_id": "t-ok", "dir_id": "dir-ok", "dir_name": "ok"})  # noqa: SLF001
    client.add_file("dir-ok", name="ok.mp4", size=99)
    # 2) 首页出现 0 字节视频后立即早停，不继续深挖子目录
    provider._journal.put(HASH_C, {"task_id": "t-zero", "dir_id": "dir-zero", "dir_name": "zero"})  # noqa: SLF001
    sub = client.create_dir("nested", "dir-zero")
    client.add_file("dir-zero", name="pending.mp4", size=0)
    client.add_file(sub["fileId"], name="other.mp4", size=100)
    # 3) 超单目录请求上限（55 层目录 > 50）安全延后，不超过 50 次请求
    deep_hash = "d" * 40
    provider._journal.put(deep_hash, {"task_id": "t-deep", "dir_id": "dir-deep-0", "dir_name": "deep"})  # noqa: SLF001
    for level in range(55):
        client.tree[f"dir-deep-{level}"] = [
            {"fileId": f"dir-deep-{level + 1}", "fileName": f"s{level}", "resType": 2}
        ]

    client.tasks = [
        {"taskId": "t-bad", "fileName": "bad", "status": 2},
        {"taskId": "t-ok", "fileName": "ok", "status": 2},
        {"taskId": "t-zero", "fileName": "zero", "status": 2},
        {"taskId": "t-deep", "fileName": "deep", "status": 2},
    ]

    by_id = {task.remote_id: task for task in provider.list_tasks()}
    assert by_id[HASH_A].state == "downloading"
    assert by_id[HASH_B].state == "completed"
    assert by_id[HASH_C].state == "downloading"
    assert sub["fileId"] not in queried
    assert by_id[deep_hash].state == "downloading"
    assert sum(1 for d in queried if d.startswith("dir-deep-")) == 50
