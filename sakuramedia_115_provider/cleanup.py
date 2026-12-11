"""115 网盘清理任务：媒体库空目录清理与已导入下载目录清理。"""

from __future__ import annotations

import json
import os
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal

from loguru import logger
from pydantic import BaseModel, ConfigDict

from .cloud115 import Cloud115Client, run_sync
from .exceptions import (
    Cloud115AuthError,
    Cloud115Error,
    Cloud115NotFoundError,
    Cloud115RiskControlError,
    safe_error_message,
)
from .offline import _is_managed_dir_name, _leftover_task_dir_id

DELETE_BATCH_SIZE = 1000
PROVIDER_KEY = "cloud115"
CLEANED_DOWNLOADS_FILENAME = "cleaned_imported_downloads.json"
STATE_SAVE_INTERVAL_TASKS = 20
STATE_SAVE_INTERVAL_SECONDS = 30.0


class CleanupConfirmParams(BaseModel):
    """Explicit acknowledgement required by the destructive manual job."""

    model_config = ConfigDict(extra="forbid")

    confirm: Literal[True]


class _CleanupProgress:
    def __init__(self, reporter, *, label="115 清理"):
        self.reporter = reporter
        self.label = label
        self.detail = ""
        self.location = None
        self.library = ""
        self.stage = ""
        self.current = self.total = 0
        self.last_report = self.last_log = float("-inf")

    def __call__(self, payload):
        stage = payload.get("text", self.stage)
        current = payload.get("current", self.current)
        total = payload.get("total", self.total)
        wait = payload.get("wait_seconds")
        summary_patch = payload.get("summary_patch")
        force = (
            bool(payload.get("force"))
            or stage != self.stage
            or (total > 0 and current == total)
            or wait is not None
        )
        self.location = payload.get("location", self.location if stage == self.stage else None)
        self.detail = payload.get("detail", self.detail if stage == self.stage else "")
        self.stage, self.current, self.total = stage, current, total
        text = f"{self.library}{stage}"
        if total > 0:
            text += f"：{current}/{total}"
        if self.detail:
            text += f" · {self.detail}"
        if wait is not None and wait > 0:
            text += f" · 请求间隔等待 {wait:.0f} 秒"
        now = time.monotonic()
        if force or now - self.last_log >= 10:
            logger.info(
                "{} task_run_id={} {}",
                self.label,
                getattr(self.reporter, "task_run_id", None),
                text + (f" cid={self.location[0]}" if self.location else ""),
            )
            self.last_log = now
        if force or now - self.last_report >= 2:
            if self.reporter is not None:
                if self.location and len(self.location[1]) > 100:
                    path = self.location[1]
                    text = text.replace(path, path[:40] + "…" + path[-59:])
                event: dict[str, Any] = {
                    "text": text,
                    "current": current,
                    "total": total,
                }
                if summary_patch is not None:
                    event["summary_patch"] = dict(summary_patch)
                if force:
                    event["force"] = True
                self.reporter.progress_callback(event)
            self.last_report = now


def cleanup_empty_media_dirs(
    reporter: Any | None,
    params: dict[str, Any] | None,
) -> dict[str, int]:
    """Delete empty descendants below every configured 115 media root."""

    _require_confirmation(params)
    return run_sync(_cleanup_empty_media_dirs(reporter=reporter))


async def _cleanup_empty_media_dirs(*, reporter: Any | None) -> dict[str, int]:
    started = time.monotonic()
    progress = _CleanupProgress(reporter, label="115 空目录清理")
    progress({"text": "读取媒体库"})
    libraries = _load_media_libraries()
    stats = {
        "libraries": len(libraries),
        "scanned_directories": 0,
        "candidate_directories": 0,
        "deleted_directories": 0,
        "skipped_directories": 0,
        "failed_libraries": 0,
    }
    for index, library in enumerate(libraries, 1):
        progress.library = f"媒体库 {index}/{len(libraries)}（ID {library.id}）· "
        progress({"text": "准备扫描", "current": 0, "total": 0})
        try:
            cookie, root_cid = _library_config(
                library,
                cookie_key="device_cookie",
                root_key="media_root_cid",
            )
            async with Cloud115Client(cookie, batch_pacing=True) as client:
                deletions, paths = await _find_empty_directories(client, root_cid, progress)
                scanned = len(paths)
                stats["scanned_directories"] += scanned
                total = sum(len(ids) for ids in deletions.values())
                stats["candidate_directories"] += total
                logger.info("115 空目录扫描完成 library_id={} root_cid={} scanned={} candidates={}",
                            library.id, root_cid, scanned, total)
                processed = 0
                progress({"text": "复核清理", "current": 0, "total": total,
                          "detail": "没有空目录需要清理" if not total else ""})
                for parent_cid in sorted(deletions):
                    for batch in _chunks(sorted(deletions[parent_cid]), DELETE_BATCH_SIZE):
                        # 整棵子树复核无文件后才删除，避免沿用扫描阶段的判空结果。
                        empty = []
                        for cid in batch:
                            progress({"detail": f"当前：{paths[cid]}", "location": (cid, paths[cid])})
                            async for _entry in client.iter_files_recursive(cid):
                                stats["skipped_directories"] += 1
                                logger.info("115 空目录清理保留目录 library_id={} cid={} path={} reason=复核发现文件",
                                            library.id, cid, paths[cid])
                                break
                            else:
                                empty.append(cid)
                        if empty:
                            progress({"detail": f"正在删除 {len(empty)} 个目录，父目录：{paths[parent_cid]}",
                                      "location": (parent_cid, paths[parent_cid])})
                            await client.delete_files(empty, parent_cid=parent_cid)
                            stats["deleted_directories"] += len(empty)
                            for cid in empty:
                                logger.info("115 空目录清理已删除目录 library_id={} parent_cid={} cid={} path={}",
                                            library.id, parent_cid, cid, paths[cid])
                        processed += len(batch)
                        progress({"current": processed, "detail": "", "location": None})
        except (Cloud115Error, OSError, TypeError, ValueError) as exc:
            stats["failed_libraries"] += 1
            logger.warning("115 空目录清理失败 library_id={} stage={} detail={} location={} error_type={} reason={}",
                           library.id, progress.stage, progress.detail, progress.location, type(exc).__name__, safe_error_message(exc))
        if reporter is not None:
            reporter.progress_callback({"summary_patch": dict(stats)})
    stats["elapsed_seconds"] = round(time.monotonic() - started)
    _emit_progress(reporter, stats,
                   f"空目录清理结束：扫描 {stats['scanned_directories']} 个目录，"
                   f"删除 {stats['deleted_directories']} 个，保留 {stats['skipped_directories']} 个，"
                   f"失败媒体库 {stats['failed_libraries']} 个")
    logger.info("115 empty-media-directory cleanup finished stats={}", stats)
    return stats


async def _load_directory_tree(
    client: Cloud115Client, root_cid: str, progress: _CleanupProgress
) -> tuple[str, dict[str, Any], dict[str, str]]:
    progress({"text": "读取目录简表", "detail": "正在读取媒体库根目录…", "current": 0, "total": 0})
    if root_cid == "0":
        raise Cloud115Error("115 账号根目录不支持子树简表，请配置具体目录")
    root = await client.file_by_id(root_cid)
    if not root.is_dir or root.entry_id != root_cid:
        raise Cloud115Error("115 返回的根目录信息不一致")
    nodes = {}
    async for row in client.iter_download_nodes(root.pickcode, directories=True, progress=progress):
        cid, parent = str(row["fid"]), str(row["pid"])
        if cid == root_cid or cid in nodes:
            raise Cloud115Error("115 目录简表包含根目录或重复目录")
        nodes[cid] = {"pid": parent, "fn": row["fn"]}
    paths = {root_cid: "/"}
    for cid in nodes:
        chain: list[str] = []
        visiting: set[str] = set()
        current = cid
        while current not in paths:
            if current not in nodes or current in visiting:
                raise Cloud115Error("115 目录简表缺少父目录或存在循环")
            visiting.add(current)
            chain.append(current)
            current = nodes[current]["pid"]
        for child in reversed(chain):
            node = nodes[child]
            paths[child] = f"{paths[node['pid']].rstrip('/')}/{node['fn']}"
    return root.pickcode, nodes, paths


async def _find_empty_directories(
    client: Cloud115Client, root_cid: str, progress: _CleanupProgress
) -> tuple[dict[str, list[str]], dict[str, str]]:
    pickcode, nodes, paths = await _load_directory_tree(client, root_cid, progress)
    occupied = {root_cid}
    async for row in client.iter_download_nodes(pickcode, directories=False, progress=progress):
        cid = str(row["pid"])
        if cid not in paths:
            raise Cloud115Error("115 文件简表包含未知父目录，停止清理")
        while cid not in occupied:
            occupied.add(cid)
            cid = nodes[cid]["pid"]
    deletions: dict[str, list[str]] = defaultdict(list)
    for cid, node in nodes.items():
        if cid not in occupied and node["pid"] in occupied:
            deletions[node["pid"]].append(cid)
    logger.info("115 空目录筛选完成：directories={} candidates={}", len(nodes), sum(map(len, deletions.values())))
    return dict(deletions), paths


def _load_media_libraries() -> tuple[Any, ...]:
    from src.model import MediaLibrary

    return tuple(
        MediaLibrary.select()
        .where(
            MediaLibrary.provider_key == PROVIDER_KEY,
            MediaLibrary.library_mode == "managed",
        )
        .order_by(MediaLibrary.id.asc())
    )


def _library_config(library: Any, *, cookie_key: str, root_key: str) -> tuple[str, str]:
    config = library.provider_config
    if not isinstance(config, dict):
        raise TypeError(f"115 媒体库配置无效 library_id={library.id}")
    cookie = config.get(cookie_key)
    root_cid = config.get(root_key)
    if (
        not isinstance(cookie, str)
        or not cookie
        or not isinstance(root_cid, str)
        or not root_cid
    ):
        raise ValueError(f"115 媒体库配置不完整 library_id={library.id}")
    return cookie, root_cid


def _require_confirmation(params: dict[str, Any] | None) -> None:
    CleanupConfirmParams.model_validate(params or {})


def _chunks(values: list[str], size: int):
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _emit_progress(
    reporter: Any | None,
    stats: dict[str, int],
    text: str,
    *,
    current: int = 0,
    total: int = 0,
) -> None:
    if reporter is not None:
        reporter.progress_callback(
            {
                "text": text,
                "current": current,
                "total": total,
                "summary_patch": dict(stats),
                "force": True,
            }
        )


def _download_cleanup_detail(stats: dict[str, int]) -> str:
    return (
        f"已清理 {stats['deleted_tasks']} · 目录 {stats['deleted_directories']} · "
        f"已不存在 {stats['already_gone_tasks']} · 失败 {stats['failed_tasks']}"
    )


def has_pending_imported_downloads(*, data_dir: Path) -> bool:
    """只读探测是否存在尚未清理的已导入 115 下载任务，供定时门控跳过空转。"""
    libraries = _load_media_libraries()
    if not libraries:
        return False
    cleaned_ids = _load_cleaned_task_ids(Path(data_dir) / CLEANED_DOWNLOADS_FILENAME)
    for library in libraries:
        for task in _load_completed_download_tasks(library.id):
            if int(task.id) not in cleaned_ids:
                return True
    return False


def cleanup_imported_downloads(
    reporter: Any | None,
    params: dict[str, Any] | None,
    *,
    data_dir: Path,
    require_confirm: bool = False,
) -> dict[str, int]:
    """Delete 115 offline tasks and their save dirs after host import completes."""
    if require_confirm:
        _require_confirmation(params)
    return run_sync(_cleanup_imported_downloads(reporter=reporter, data_dir=Path(data_dir)))


def _completed_dir_ref(task: Any) -> tuple[bool, str | None]:
    """从 DownloadTask.completed_source_ref 读取导入源目录 ID。

    返回 `(has_ref, dir_cid)`：当任务明确记录了非目录导入源（例如单文件 entry）
    时返回 `(True, None)`，避免后续退回目录名兜底误删其它目录。
    """
    ref = getattr(task, "completed_source_ref", None)
    if not isinstance(ref, dict):
        return False, None
    if ref.get("kind") == "cloud115_dir":
        cid = str(ref.get("cid") or "").strip()
        return True, cid or None
    return True, None


async def _cleanup_imported_downloads(
    *,
    reporter: Any | None,
    data_dir: Path,
) -> dict[str, int]:
    progress = _CleanupProgress(reporter, label="115 已导入下载清理")
    progress({"text": "读取媒体库", "current": 0, "total": 0})
    libraries = _load_media_libraries()
    state_path = data_dir / CLEANED_DOWNLOADS_FILENAME
    cleaned_ids = _load_cleaned_task_ids(state_path)
    stats = {
        "libraries": len(libraries),
        "checked_tasks": 0,
        "deleted_tasks": 0,
        "deleted_directories": 0,
        "already_gone_tasks": 0,
        "failed_tasks": 0,
        "failed_libraries": 0,
    }
    processed_total = 0
    state_dirty = False
    library_dirty = False
    dirty_since_save = 0
    last_save_at = time.monotonic()

    def _flush_state(*, force: bool = False) -> None:
        nonlocal state_dirty, library_dirty, dirty_since_save, last_save_at
        if not library_dirty:
            return
        now = time.monotonic()
        if (
            not force
            and dirty_since_save < STATE_SAVE_INTERVAL_TASKS
            and now - last_save_at < STATE_SAVE_INTERVAL_SECONDS
        ):
            return
        _save_cleaned_task_ids(state_path, cleaned_ids)
        state_dirty = library_dirty = False
        dirty_since_save = 0
        last_save_at = now

    def _finish_task(
        processed: int, total_pending: int, *, cleaned_task_id: int | None = None
    ) -> None:
        nonlocal state_dirty, library_dirty, dirty_since_save, processed_total
        if cleaned_task_id is not None:
            cleaned_ids.add(cleaned_task_id)
            state_dirty = library_dirty = True
            dirty_since_save += 1
            _flush_state()
        processed_total += 1
        progress(
            {
                "current": processed,
                "total": total_pending,
                "detail": _download_cleanup_detail(stats),
                "summary_patch": stats,
            }
        )

    try:
        for index, library in enumerate(libraries, 1):
            pending_tasks = [
                task
                for task in _load_completed_download_tasks(library.id)
                if int(task.id) not in cleaned_ids
            ]
            if not pending_tasks:
                continue
            stats["checked_tasks"] += len(pending_tasks)
            library_dirty = False
            dirty_since_save = 0
            last_save_at = time.monotonic()
            progress.library = f"媒体库 {index}/{len(libraries)}（ID {library.id}）· "
            try:
                cookie, raw_downloads_root = _library_config(
                    library,
                    cookie_key="device_cookie",
                    root_key="downloads_root_cid",
                )
                downloads_root = raw_downloads_root.strip()
                media_root = str(
                    (library.provider_config or {}).get("media_root_cid") or ""
                ).strip()
                protected_cids = {"", "0", downloads_root}
                if media_root:
                    protected_cids.add(media_root)
                pending_hashes = {
                    str(task.remote_id or "").strip().lower()
                    for task in pending_tasks
                    if str(task.remote_id or "").strip()
                }
                async with Cloud115Client(
                    cookie, batch_pacing=True, progress_callback=progress
                ) as client:
                    progress(
                        {
                            "text": "阶段 1/3 · 拉取离线任务列表",
                            "current": 0,
                            "total": 0,
                            "detail": "正在等待 115 响应",
                            "summary_patch": stats,
                        }
                    )
                    offline_by_hash = await _load_all_offline_tasks(
                        client, progress=progress
                    )
                    progress(
                        {
                            "text": "阶段 2/3 · 扫描下载目录",
                            "current": 0,
                            "total": 0,
                            "detail": "正在等待 115 响应",
                        }
                    )
                    entries = await client.list_directory(downloads_root)
                    progress(
                        {
                            "current": len(entries),
                            "total": len(entries),
                            "detail": f"已发现 {len(entries)} 项",
                            "force": True,
                        }
                    )
                    managed_ids = {
                        entry.entry_id.strip()
                        for entry in entries
                        if entry.is_dir
                        and entry.entry_id.strip()
                        and _is_managed_dir_name(entry.name)
                    }
                    # 仍有其它未进入本轮清理的 115 离线任务共用该保存目录时，只删当前任务记录、不删目录。
                    shared_save_dirs = {
                        item.save_dir_id.strip()
                        for info_hash, item in offline_by_hash.items()
                        if info_hash not in pending_hashes and item.save_dir_id.strip()
                    }
                    deleted_dir_ids: set[str] = set()
                    total_pending = len(pending_tasks)
                    progress(
                        {
                            "text": "阶段 3/3 · 清理已导入任务",
                            "current": 0,
                            "total": total_pending,
                            "detail": _download_cleanup_detail(stats),
                            "summary_patch": stats,
                        }
                    )
                    for processed, task in enumerate(pending_tasks, 1):
                        task_id = int(task.id)
                        remote_id = str(task.remote_id or "").strip()
                        if not remote_id:
                            stats["already_gone_tasks"] += 1
                            _finish_task(processed, total_pending, cleaned_task_id=task_id)
                            continue
                        offline_task = offline_by_hash.get(remote_id.lower())
                        directory_id: str | None = None
                        if offline_task is not None:
                            candidate = offline_task.save_dir_id.strip()
                            if candidate in protected_cids:
                                if candidate:
                                    logger.warning(
                                        "115 已导入下载清理跳过受保护目录 library_id={} task_id={} cid={}",
                                        library.id,
                                        task_id,
                                        candidate,
                                    )
                            elif candidate in managed_ids:
                                directory_id = candidate
                        else:
                            has_ref, ref_cid = _completed_dir_ref(task)
                            if has_ref:
                                if ref_cid in protected_cids:
                                    if ref_cid:
                                        logger.warning(
                                            "115 已导入下载清理跳过受保护目录 library_id={} task_id={} cid={}",
                                            library.id,
                                            task_id,
                                            ref_cid,
                                        )
                                elif ref_cid and ref_cid in managed_ids:
                                    directory_id = ref_cid
                            else:
                                fallback_cid = _leftover_task_dir_id(entries, remote_id)
                                if fallback_cid is not None:
                                    fallback_cid = fallback_cid.strip()
                                    if fallback_cid in protected_cids:
                                        logger.warning(
                                            "115 已导入下载清理跳过受保护目录 library_id={} task_id={} cid={}",
                                            library.id,
                                            task_id,
                                            fallback_cid,
                                        )
                                    elif fallback_cid in managed_ids:
                                        directory_id = fallback_cid
                        if directory_id is not None and directory_id in shared_save_dirs:
                            logger.info(
                                "115 已导入下载清理跳过共享任务目录 library_id={} task_id={} cid={}",
                                library.id,
                                task_id,
                                directory_id,
                            )
                            directory_id = None
                        if offline_task is None and directory_id is None:
                            stats["already_gone_tasks"] += 1
                            _finish_task(processed, total_pending, cleaned_task_id=task_id)
                            continue
                        try:
                            # 先删目录再删离线记录：若删目录瞬时失败，下次重试仍能通过离线任务拿到 save_dir_id，
                            # 避免 ed2k/http 或历史 task-* 目录失去映射后永久残留。
                            deleted_dir = False
                            if directory_id is not None and directory_id not in deleted_dir_ids:
                                try:
                                    await client.delete_files(
                                        [directory_id], parent_cid=downloads_root
                                    )
                                    deleted_dir = True
                                    deleted_dir_ids.add(directory_id)
                                except Cloud115NotFoundError:
                                    pass
                            deleted_offline = False
                            if offline_task is not None:
                                try:
                                    # 传 delete_files=False（flag=0）只删离线记录，
                                    # 避免 115 按 fid 误删已被 move 入媒体库的文件；目录已由上方定向删除。
                                    await client.delete_offline_task(
                                        offline_task.info_hash or remote_id,
                                        delete_files=False,
                                    )
                                    deleted_offline = True
                                except Cloud115NotFoundError:
                                    pass
                        except (Cloud115AuthError, Cloud115RiskControlError):
                            raise
                        except Cloud115Error as exc:
                            stats["failed_tasks"] += 1
                            logger.warning(
                                "115 已导入下载清理失败 library_id={} task_id={} remote_id={} error_type={} errno={} reason={}",
                                library.id,
                                task_id,
                                remote_id,
                                type(exc).__name__,
                                getattr(exc, "errno", None),
                                safe_error_message(exc),
                            )
                            _finish_task(processed, total_pending)
                            continue
                        if deleted_offline or deleted_dir:
                            stats["deleted_tasks"] += 1
                        else:
                            stats["already_gone_tasks"] += 1
                        if deleted_dir:
                            stats["deleted_directories"] += 1
                        logger.info(
                            "115 已导入下载已清理 library_id={} task_id={} remote_id={} save_dir_cid={}",
                            library.id,
                            task_id,
                            remote_id,
                            directory_id,
                        )
                        _finish_task(processed, total_pending, cleaned_task_id=task_id)
            except (Cloud115Error, OSError, TypeError, ValueError) as exc:
                stats["failed_libraries"] += 1
                logger.warning(
                    "115 已导入下载清理媒体库失败 library_id={} error_type={} errno={} reason={}",
                    library.id,
                    type(exc).__name__,
                    getattr(exc, "errno", None),
                    safe_error_message(exc),
                )
            _flush_state(force=True)
    finally:
        if state_dirty:
            _save_cleaned_task_ids(state_path, cleaned_ids)
    remaining_tasks = max(0, stats["checked_tasks"] - processed_total)
    final_text = (
        f"115 已导入下载清理完成：检查 {stats['checked_tasks']} 个，"
        f"清理 {stats['deleted_tasks']} 个（目录 {stats['deleted_directories']} 个），"
        f"已不存在 {stats['already_gone_tasks']} 个，失败 {stats['failed_tasks']} 个"
    )
    if remaining_tasks > 0:
        final_text += f"，未处理 {remaining_tasks} 个"
    if stats["failed_libraries"] > 0:
        final_text += f"，失败媒体库 {stats['failed_libraries']} 个"
    _emit_progress(
        reporter,
        stats,
        final_text,
        current=processed_total,
        total=stats["checked_tasks"],
    )
    return stats


async def _load_all_offline_tasks(
    client: Cloud115Client,
    *,
    progress: _CleanupProgress | None = None,
) -> dict[str, Any]:
    by_hash: dict[str, Any] = {}
    page = 1
    while True:
        tasks, page_count = await client.list_offline_tasks(page=page)
        for task in tasks:
            if task.info_hash:
                by_hash[task.info_hash.lower()] = task
        done = page >= page_count or not tasks
        if progress is not None:
            total_pages = page if done and not tasks else max(page, page_count)
            progress(
                {
                    "current": page,
                    "total": total_pages,
                    "detail": f"已获取 {len(by_hash)} 条离线记录",
                    "force": done,
                }
            )
        if done:
            return by_hash
        page += 1


def _load_completed_download_tasks(library_id: int) -> tuple[Any, ...]:
    from src.model import DownloadClient, DownloadTask

    return tuple(
        DownloadTask.select(
            DownloadTask.id,
            DownloadTask.remote_id,
            DownloadTask.completed_source_ref,
        )
        .join(DownloadClient)
        .where(
            (DownloadClient.library == library_id)
            & (DownloadTask.state == "completed")
            & (DownloadTask.import_status == "completed")
        )
        .order_by(DownloadTask.id.asc())
    )


def _load_cleaned_task_ids(path: Path) -> set[int]:
    if not path.is_file():
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(raw, list):
        return set()
    return {item for item in raw if isinstance(item, int) and not isinstance(item, bool)}


def _save_cleaned_task_ids(path: Path, task_ids: set[int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(sorted(task_ids)), encoding="utf-8")
    os.replace(tmp, path)
