from types import SimpleNamespace

import pytest
from sakuramedia_115_provider import cleanup

SHA1 = "A" * 40


def directory(cid, parent="root"):
    return SimpleNamespace(
        entry_id=cid, parent_id=parent, name=f"task-{cid}", is_dir=True
    )


def video(parent, *, sha1=SHA1, size=100):
    return SimpleNamespace(
        parent_id=parent,
        name="movie.mp4",
        is_dir=False,
        sha1=sha1,
        size_bytes=size,
        is_video=True,
    )


class Reporter:
    task_run_id = 42

    def __init__(self):
        self.events = []
        self.summary = {}

    def progress_callback(self, payload):
        self.events.append(payload)
        self.summary.update(payload.get("summary_patch", {}))


class TreeClient:
    def __init__(self):
        self.tree = {}
        self.files = {}
        self.deleted = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        pass

    async def file_by_id(self, cid):
        return SimpleNamespace(pickcode=cid, entry_id=cid, is_dir=True)

    async def iter_download_nodes(self, pickcode, *, directories, progress):
        for entries in self.tree.values():
            for entry in entries:
                if entry.is_dir == directories:
                    if directories:
                        yield {"fid": entry.entry_id, "pid": entry.parent_id, "fn": entry.name}
                    else:
                        yield {"pid": entry.parent_id, "fs": entry.size_bytes}

    async def iter_files_recursive(self, cid):
        for entry in self.files[cid]:
            yield entry

    async def delete_files(self, ids, *, parent_cid):
        self.deleted.append((ids, parent_cid))


@pytest.fixture
def client(monkeypatch):
    client = TreeClient()
    library = SimpleNamespace(
        id=1,
        provider_config={
            "device_cookie": "cookie",
            "media_root_cid": "root",
        },
    )
    monkeypatch.setattr(cleanup, "Cloud115Client", lambda *args, **kwargs: client)
    monkeypatch.setattr(cleanup, "_load_media_libraries", lambda: (library,))
    return client


def test_empty_cleanup_preserves_files_and_root_and_rechecks_nested_writes(client, log_messages):
    client.tree = {
        "root": (
            video("root"),
            directory("outer"),
            directory("changed"),
            directory("full"),
        ),
        "outer": (directory("inner", "outer"),),
        "inner": (),
        "changed": (directory("changed-inner", "changed"),),
        "changed-inner": (),
        "full": (video("full"), directory("empty", "full")),
        "empty": (),
    }
    # 初次扫描为空的子树，在删除前复核时出现了深层文件。
    client.files = {"outer": (), "changed": (video("changed-inner"),), "empty": ()}

    reporter = Reporter()
    result = cleanup.cleanup_empty_media_dirs(reporter, {"confirm": True})

    assert client.deleted == [(["empty"], "full"), (["outer"], "root")]
    assert result["scanned_directories"] == 7
    assert result["skipped_directories"] == 1
    assert reporter.summary == result
    assert any("正在读取媒体库根目录…" in event.get("text", "") for event in reporter.events)
    assert any(event.get("current") == event.get("total") == 3 for event in reporter.events)
    assert any("保留目录" in message and "cid=changed" in message and "path=/task-changed" in message for message in log_messages)
    assert any("已删除目录" in message and "cid=outer" in message and "path=/task-outer" in message for message in log_messages)


def test_cleanup_preserves_counts_when_second_batch_fails(client, monkeypatch):
    client.tree = {"root": (directory("a"), directory("b")), "a": (), "b": ()}
    client.files = {"root": (video("a"), video("b")), "a": (), "b": ()}
    delete_files = client.delete_files

    async def fail_second_batch(ids, *, parent_cid):
        if client.deleted:
            raise cleanup.Cloud115Error("second batch failed")
        await delete_files(ids, parent_cid=parent_cid)

    monkeypatch.setattr(client, "delete_files", fail_second_batch)
    monkeypatch.setattr(cleanup, "DELETE_BATCH_SIZE", 1)

    reporter = Reporter()
    result = cleanup.cleanup_empty_media_dirs(reporter, {"confirm": True})

    assert client.deleted == [(["a"], "root")]
    assert result["deleted_directories"] == 1
    assert result["failed_libraries"] == 1


@pytest.mark.parametrize("params", [{}, {"confirm": False}])
def test_cleanup_requires_confirmation_before_accessing_data(monkeypatch, params):
    def unexpected_access():
        pytest.fail("未确认时不应读取清理数据")

    monkeypatch.setattr(cleanup, "_load_media_libraries", unexpected_access)

    with pytest.raises(ValueError):
        cleanup.cleanup_empty_media_dirs(None, params)


def test_empty_cleanup_reports_directory_stage_before_waiting_for_115(client, monkeypatch):
    client.tree["root"] = (directory("a"),)
    reporter = Reporter()

    async def fail_directory_info(cid):
        assert reporter.events[-1]["text"].endswith("正在读取媒体库根目录…")
        raise cleanup.Cloud115Error("115 unavailable")

    monkeypatch.setattr(client, "file_by_id", fail_directory_info)
    result = cleanup.cleanup_empty_media_dirs(reporter, {"confirm": True})
    assert not client.deleted
    assert result["failed_libraries"] == 1


def test_cleanup_throttles_progress_and_restores_stage_after_wait(
    monkeypatch, log_messages
):
    now = [0.0]
    monkeypatch.setattr(cleanup.time, "monotonic", lambda: now[0])
    reporter = Reporter()
    progress = cleanup._CleanupProgress(reporter)
    progress({"text": "核对目录归属", "current": 0, "total": 100})
    for value in range(1, 12):
        now[0] = value
        progress({"text": "核对目录归属", "current": value, "total": 100})
    assert len(reporter.events) == 6
    assert len(log_messages) == 2
    progress({"wait_seconds": 23})
    assert reporter.events[-1]["text"].endswith("请求间隔等待 23 秒")
    assert reporter.events[-1]["current"] == 11
    progress({"wait_seconds": 0})
    assert reporter.events[-1]["text"] == "核对目录归属：11/100"
    progress({"text": "读取目录", "current": 0, "total": 0})
    assert reporter.events[-1]["total"] == 0


@pytest.mark.parametrize("invalid", ["orphan", "cycle", "unknown_file_parent"])
def test_empty_cleanup_rejects_incomplete_tree_before_deletion(client, invalid):
    client.tree = {"root": (directory("empty"),)}
    if invalid == "orphan":
        client.tree["bad"] = (directory("orphan", "missing"),)
    elif invalid == "cycle":
        client.tree["bad"] = (directory("a", "b"), directory("b", "a"))
    else:
        client.tree["bad"] = (video("missing"),)
    result = cleanup.cleanup_empty_media_dirs(Reporter(), {"confirm": True})
    assert result["failed_libraries"] == 1
    assert client.deleted == []


def test_empty_cleanup_preserves_zero_byte_files_and_selects_maximal_subtrees(client):
    client.tree = {
        "root": (directory("empty"), directory("occupied")),
        "empty": (directory("child", "empty"),),
        "occupied": (video("occupied", size=0),),
    }
    client.files["empty"] = ()
    result = cleanup.cleanup_empty_media_dirs(Reporter(), {"confirm": True})
    assert result["failed_libraries"] == 0
    assert client.deleted == [(["empty"], "root")]


class _DownloadCleanupClient:
    def __init__(
        self,
        *,
        offline_tasks,
        entries,
        fail_delete_dir: Exception | bool = False,
        fail_delete_task: Exception | None = None,
    ):
        self.offline_tasks = list(offline_tasks)
        self.entries = list(entries)
        self.fail_delete_dir = fail_delete_dir
        self.fail_delete_task = fail_delete_task
        self.entered = 0
        self.init_kwargs: list[dict] = []
        self.events: list[tuple[str, object]] = []
        self.deleted_tasks: list[tuple[str, bool]] = []
        self.deleted_files: list[tuple[list[str], str | None]] = []

    async def __aenter__(self):
        self.entered += 1
        return self

    async def __aexit__(self, *_exc):
        return None

    async def list_offline_tasks(self, *, page: int = 1):
        return tuple(self.offline_tasks), 1

    async def list_directory(self, cid: str):
        return tuple(self.entries)

    async def delete_offline_task(self, info_hash: str, *, delete_files: bool):
        self.events.append(("task", info_hash))
        if self.fail_delete_task is not None:
            raise self.fail_delete_task
        self.deleted_tasks.append((info_hash, delete_files))
        self.offline_tasks = [
            item
            for item in self.offline_tasks
            if item.info_hash.lower() != info_hash.lower()
        ]

    async def delete_files(self, ids: list[str], *, parent_cid: str | None = None):
        self.events.append(("dir", list(ids)))
        if isinstance(self.fail_delete_dir, Exception):
            raise self.fail_delete_dir
        if self.fail_delete_dir:
            from sakuramedia_115_provider.exceptions import Cloud115Error

            raise Cloud115Error("temporary")
        self.deleted_files.append((list(ids), parent_cid))


def _make_download_client_factory(fake_client: _DownloadCleanupClient):
    def _factory(*_args, **kwargs):
        fake_client.init_kwargs.append(kwargs)
        return fake_client

    return _factory


def test_cleanup_imported_downloads_requires_confirmation_when_flagged(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        cleanup,
        "_load_media_libraries",
        lambda: pytest.fail("未确认时不应读取清理数据"),
    )
    with pytest.raises(ValueError):
        cleanup.cleanup_imported_downloads(
            None, {}, data_dir=tmp_path, require_confirm=True
        )
    with pytest.raises(ValueError):
        cleanup.cleanup_imported_downloads(
            None, {"confirm": False}, data_dir=tmp_path, require_confirm=True
        )


def test_cleanup_imported_downloads_deletes_once_and_never_deletes_root(
    monkeypatch, tmp_path
):
    info_hash_1 = "1" * 40
    info_hash_2 = "2" * 40
    library = SimpleNamespace(
        id=1,
        provider_config={
            "device_cookie": "cookie",
            "media_root_cid": "media-root",
            "downloads_root_cid": "dl-root",
        },
    )
    fake_client = _DownloadCleanupClient(
        offline_tasks=[
            SimpleNamespace(info_hash=info_hash_1, save_dir_id="dir-1"),
            # 即使远端任务指向下载根目录本身，也绝不能删除根目录。
            SimpleNamespace(info_hash=info_hash_2, save_dir_id="dl-root"),
        ],
        entries=[
            SimpleNamespace(entry_id="dir-1", name=f"ABC-001-{info_hash_1[:6]}", is_dir=True),
            SimpleNamespace(entry_id="loose-file", name="loose.mp4", is_dir=False),
        ],
    )
    tasks = (
        SimpleNamespace(id=101, remote_id=info_hash_1),
        SimpleNamespace(id=102, remote_id=info_hash_2),
    )
    monkeypatch.setattr(cleanup, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(cleanup, "_load_completed_download_tasks", lambda _lib_id: tasks)
    monkeypatch.setattr(
        cleanup, "Cloud115Client", _make_download_client_factory(fake_client)
    )

    first = cleanup.cleanup_imported_downloads(Reporter(), {}, data_dir=tmp_path)
    assert first["deleted_tasks"] == 2
    assert first["deleted_directories"] == 1
    assert fake_client.deleted_tasks == [(info_hash_1, False), (info_hash_2, False)]
    assert fake_client.deleted_files == [(["dir-1"], "dl-root")]
    assert fake_client.events[:2] == [("dir", ["dir-1"]), ("task", info_hash_1)]
    assert len(fake_client.init_kwargs) == 1
    assert fake_client.init_kwargs[0]["batch_pacing"] is True
    assert callable(fake_client.init_kwargs[0]["progress_callback"])
    assert fake_client.entered == 1

    # 二次执行无新增任务，不得发起任何 115 网络请求。
    second = cleanup.cleanup_imported_downloads(Reporter(), {}, data_dir=tmp_path)
    assert second["checked_tasks"] == 0
    assert fake_client.entered == 1


def test_cleanup_imported_downloads_retries_after_transient_error(monkeypatch, tmp_path):
    # ed2k/http 任务目录后缀与 115 返回的 info_hash 不同：删目录失败时不得先删离线记录，
    # 否则重试会失去 save_dir_id 映射导致目录永久残留。
    info_hash = "3" * 40
    library = SimpleNamespace(
        id=1,
        provider_config={
            "device_cookie": "cookie",
            "media_root_cid": "media-root",
            "downloads_root_cid": "dl-root",
        },
    )
    fake_client = _DownloadCleanupClient(
        offline_tasks=[SimpleNamespace(info_hash=info_hash, save_dir_id="dir-3")],
        entries=[SimpleNamespace(entry_id="dir-3", name="movie-abcdef", is_dir=True)],
        fail_delete_dir=True,
    )
    tasks = (SimpleNamespace(id=201, remote_id=info_hash),)
    monkeypatch.setattr(cleanup, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(cleanup, "_load_completed_download_tasks", lambda _lib_id: tasks)
    monkeypatch.setattr(
        cleanup, "Cloud115Client", _make_download_client_factory(fake_client)
    )

    failed = cleanup.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert failed["failed_tasks"] == 1
    assert failed["deleted_tasks"] == 0
    assert fake_client.deleted_tasks == []

    fake_client.fail_delete_dir = False
    retried = cleanup.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert retried["failed_tasks"] == 0
    assert retried["deleted_tasks"] == 1
    assert retried["deleted_directories"] == 1
    assert fake_client.deleted_files == [(["dir-3"], "dl-root")]
    assert fake_client.deleted_tasks == [(info_hash, False)]


def test_cleanup_imported_downloads_skips_shared_dir_and_uses_completed_source_ref(
    monkeypatch, tmp_path
):
    hash_done = "4" * 40
    hash_active = "5" * 40
    hash_ed2k_gone = "6" * 40
    hash_root_ref = "7" * 40
    hash_entry_ref = "8" * 40
    library = SimpleNamespace(
        id=1,
        provider_config={
            "device_cookie": "cookie",
            "media_root_cid": "media-root",
            "downloads_root_cid": "dl-root",
        },
    )
    fake_client = _DownloadCleanupClient(
        offline_tasks=[
            SimpleNamespace(info_hash=hash_done, save_dir_id="dir-shared"),
            # 仍在下载/未导入完成的任务共用同一目录。
            SimpleNamespace(info_hash=hash_active, save_dir_id="dir-shared"),
        ],
        entries=[
            SimpleNamespace(entry_id="dir-shared", name=f"SHARED-{hash_done[:6]}", is_dir=True),
            SimpleNamespace(entry_id="dir-ed2k", name="video-fedcba", is_dir=True),
            # 即使根目录里恰有同前缀目录，单文件/根目录 ref 任务也不得退回按前缀猜目录。
            SimpleNamespace(entry_id="dir-decoy-root", name=f"DECOY-{hash_root_ref[:6]}", is_dir=True),
            SimpleNamespace(entry_id="dir-decoy-entry", name=f"DECOY-{hash_entry_ref[:6]}", is_dir=True),
        ],
    )
    tasks = (
        SimpleNamespace(id=301, remote_id=hash_done),
        SimpleNamespace(
            id=302,
            remote_id=hash_ed2k_gone,
            completed_source_ref={"version": 1, "kind": "cloud115_dir", "cid": "dir-ed2k"},
        ),
        SimpleNamespace(
            id=303,
            remote_id=hash_root_ref,
            completed_source_ref={"version": 1, "kind": "cloud115_dir", "cid": "dl-root"},
        ),
        SimpleNamespace(
            id=304,
            remote_id=hash_entry_ref,
            completed_source_ref={"version": 1, "kind": "cloud115_entry", "fid": "f-1"},
        ),
    )
    monkeypatch.setattr(cleanup, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(cleanup, "_load_completed_download_tasks", lambda _lib_id: tasks)
    monkeypatch.setattr(
        cleanup, "Cloud115Client", _make_download_client_factory(fake_client)
    )

    result = cleanup.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert result["deleted_tasks"] == 2
    assert result["deleted_directories"] == 1
    assert result["already_gone_tasks"] == 2
    assert fake_client.deleted_tasks == [(hash_done, False)]
    assert fake_client.deleted_files == [(["dir-ed2k"], "dl-root")]


def test_cleanup_imported_downloads_aborts_library_on_risk_control(
    monkeypatch, tmp_path
):
    from sakuramedia_115_provider.exceptions import Cloud115RiskControlError

    hash_1 = "a" * 40
    hash_2 = "b" * 40
    library = SimpleNamespace(
        id=1,
        provider_config={
            "device_cookie": "cookie",
            "media_root_cid": "media-root",
            "downloads_root_cid": "dl-root",
        },
    )
    fake_client = _DownloadCleanupClient(
        offline_tasks=[
            SimpleNamespace(info_hash=hash_1, save_dir_id="dir-1"),
            SimpleNamespace(info_hash=hash_2, save_dir_id="dir-2"),
        ],
        entries=[
            SimpleNamespace(entry_id="dir-1", name=f"A-{hash_1[:6]}", is_dir=True),
            SimpleNamespace(entry_id="dir-2", name=f"B-{hash_2[:6]}", is_dir=True),
        ],
        fail_delete_dir=Cloud115RiskControlError("HTTP 405"),
    )
    tasks = (
        SimpleNamespace(id=401, remote_id=hash_1),
        SimpleNamespace(id=402, remote_id=hash_2),
    )
    monkeypatch.setattr(cleanup, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(cleanup, "_load_completed_download_tasks", lambda _lib_id: tasks)
    monkeypatch.setattr(
        cleanup, "Cloud115Client", _make_download_client_factory(fake_client)
    )

    result = cleanup.cleanup_imported_downloads(None, {}, data_dir=tmp_path)
    assert result["failed_libraries"] == 1
    assert result["failed_tasks"] == 0
    # 首个任务触发风控后立即中止，不得继续打第二个任务。
    assert fake_client.events == [("dir", ["dir-1"])]


def test_has_pending_imported_downloads_checks_uncleaned_tasks(monkeypatch, tmp_path):
    library = SimpleNamespace(id=1, provider_config={})
    monkeypatch.setattr(cleanup, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(
        cleanup,
        "_load_completed_download_tasks",
        lambda _lib_id: (SimpleNamespace(id=101),),
    )

    assert cleanup.has_pending_imported_downloads(data_dir=tmp_path) is True

    cleanup._save_cleaned_task_ids(
        tmp_path / cleanup.CLEANED_DOWNLOADS_FILENAME,
        {101},
    )
    assert cleanup.has_pending_imported_downloads(data_dir=tmp_path) is False


def test_cleanup_imported_downloads_reports_staged_progress_and_cumulative_summary(
    monkeypatch, tmp_path
):
    now = [0.0]

    def tick() -> float:
        now[0] += 3.0
        return now[0]

    monkeypatch.setattr(cleanup.time, "monotonic", tick)

    hash_ok = "1" * 40
    hash_fail = "2" * 40
    hash_gone = "3" * 40
    library = SimpleNamespace(
        id=3,
        provider_config={
            "device_cookie": "cookie",
            "media_root_cid": "media-root",
            "downloads_root_cid": "dl-root",
        },
    )

    class PagedClient(_DownloadCleanupClient):
        async def list_offline_tasks(self, *, page: int = 1):
            if page == 1:
                return (SimpleNamespace(info_hash=hash_ok, save_dir_id="dir-1"),), 2
            return (SimpleNamespace(info_hash=hash_fail, save_dir_id="dir-2"),), 2

        async def delete_files(self, ids: list[str], *, parent_cid: str | None = None):
            if ids == ["dir-2"]:
                raise cleanup.Cloud115Error("删除[X]操作尚未执行完成，请稍后再试！", errno=990017)
            await super().delete_files(ids, parent_cid=parent_cid)

    fake_client = PagedClient(
        offline_tasks=[],
        entries=[
            SimpleNamespace(entry_id="dir-1", name=f"A-{hash_ok[:6]}", is_dir=True),
            SimpleNamespace(entry_id="dir-2", name=f"B-{hash_fail[:6]}", is_dir=True),
        ],
    )
    tasks = (
        SimpleNamespace(id=501, remote_id=hash_ok),
        SimpleNamespace(id=502, remote_id=hash_fail),
        SimpleNamespace(id=503, remote_id=hash_gone),
    )
    monkeypatch.setattr(cleanup, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(cleanup, "_load_completed_download_tasks", lambda _lib_id: tasks)
    monkeypatch.setattr(
        cleanup, "Cloud115Client", _make_download_client_factory(fake_client)
    )

    reporter = Reporter()
    result = cleanup.cleanup_imported_downloads(reporter, {}, data_dir=tmp_path)

    assert result["checked_tasks"] == 3
    assert result["deleted_tasks"] == 1
    assert result["already_gone_tasks"] == 1
    assert result["failed_tasks"] == 1
    assert result["failed_libraries"] == 0

    stage1 = [e for e in reporter.events if "阶段 1/3 · 拉取离线任务列表" in e["text"]]
    assert [(e["current"], e["total"]) for e in stage1] == [(0, 0), (1, 2), (2, 2)]

    stage2 = [e for e in reporter.events if "阶段 2/3 · 扫描下载目录" in e["text"]]
    assert [(e["current"], e["total"]) for e in stage2] == [(0, 0), (2, 2)]

    stage3 = [e for e in reporter.events if "阶段 3/3 · 清理已导入任务" in e["text"]]
    assert [(e["current"], e["total"]) for e in stage3] == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert "已清理 1" in stage3[-1]["text"]
    assert "已不存在 1" in stage3[-1]["text"]
    assert "失败 1" in stage3[-1]["text"]
    assert stage3[-1]["summary_patch"] == result

    final_event = reporter.events[-1]
    assert final_event["current"] == 3
    assert final_event["total"] == 3
    assert final_event["force"] is True
    assert "失败 1 个" in final_event["text"]


def test_cleanup_imported_downloads_flushes_state_incrementally_before_abort(
    monkeypatch, tmp_path
):
    from sakuramedia_115_provider.exceptions import Cloud115RiskControlError

    monkeypatch.setattr(cleanup, "STATE_SAVE_INTERVAL_TASKS", 2)
    monkeypatch.setattr(cleanup, "STATE_SAVE_INTERVAL_SECONDS", 9999.0)

    hashes = [f"{i}" * 40 for i in range(1, 5)]
    library = SimpleNamespace(
        id=3,
        provider_config={
            "device_cookie": "cookie",
            "media_root_cid": "media-root",
            "downloads_root_cid": "dl-root",
        },
    )
    saved_snapshots: list[list[int]] = []
    real_save = cleanup._save_cleaned_task_ids

    def spy_save(path, task_ids):
        saved_snapshots.append(sorted(task_ids))
        real_save(path, task_ids)

    class AbortOnThirdClient(_DownloadCleanupClient):
        async def delete_files(self, ids: list[str], *, parent_cid: str | None = None):
            if ids == ["dir-3"]:
                raise Cloud115RiskControlError("HTTP 405")
            await super().delete_files(ids, parent_cid=parent_cid)

    fake_client = AbortOnThirdClient(
        offline_tasks=[
            SimpleNamespace(info_hash=h, save_dir_id=f"dir-{idx}")
            for idx, h in enumerate(hashes, 1)
        ],
        entries=[
            SimpleNamespace(entry_id=f"dir-{idx}", name=f"M-{h[:6]}", is_dir=True)
            for idx, h in enumerate(hashes, 1)
        ],
    )
    tasks = tuple(
        SimpleNamespace(id=600 + idx, remote_id=h) for idx, h in enumerate(hashes, 1)
    )
    monkeypatch.setattr(cleanup, "_save_cleaned_task_ids", spy_save)
    monkeypatch.setattr(cleanup, "_load_media_libraries", lambda: (library,))
    monkeypatch.setattr(cleanup, "_load_completed_download_tasks", lambda _lib_id: tasks)
    monkeypatch.setattr(
        cleanup, "Cloud115Client", _make_download_client_factory(fake_client)
    )

    reporter = Reporter()
    result = cleanup.cleanup_imported_downloads(reporter, {}, data_dir=tmp_path)

    assert result["deleted_tasks"] == 2
    assert result["failed_libraries"] == 1
    # 第 2 条完成后即增量落盘，不等整库结束。
    assert saved_snapshots == [[601, 602]]
    assert cleanup._load_cleaned_task_ids(
        tmp_path / cleanup.CLEANED_DOWNLOADS_FILENAME
    ) == {601, 602}
    final_event = reporter.events[-1]
    assert final_event["current"] == 2
    assert final_event["total"] == 4
    assert "未处理 2 个" in final_event["text"]
    assert "失败媒体库 1 个" in final_event["text"]
