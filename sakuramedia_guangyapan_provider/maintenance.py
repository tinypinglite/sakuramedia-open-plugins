"""光鸭云盘的维护与清理任务。

1. `clear_recycle_bin`：清空光鸭回收站。实测 `clear_recycle_bin` 是**异步/最终一致**的
   （调用后约 1 分钟才真正清空），所以必须轮询到回收站为空才算成功（`endpoints.md` §5.5）。
2. `cleanup_empty_media_dirs`：删除媒体目录下的空子目录（导入/删除影片后残留的 `jav/<番号>/`）。
   删除前会对每个候选目录**重新列一次目录**，避免扫描快照与真实状态不一致时误删；
   删除走**回收站**（一步）而不是永久删除——扫的是网络快照，误删要能捞回来，
   确定性清理由「清空回收站」任务负责。
3. `cleanup_imported_downloads`：清理已导入完成的光鸭云添加任务及其保存目录。
   开启自动开关时按 cron 定时执行，关闭开关时需显式确认才能手动触发。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Literal

from loguru import logger
from pydantic import BaseModel, ConfigDict

from .exceptions import (
    GuangyapanAuthError,
    GuangyapanError,
    GuangyapanNotFoundError,
    GuangyapanRateLimitError,
    safe_error_message,
)
from .guangya import DELETE_BATCH_LIMIT, GuangyapanClient
from .journal import OperationJournal
from .library_tree import load_library_tree
from .offline import _canonical_btih, _list_child_dir_ids

PROVIDER_KEY = "guangyapan"
CLEAR_RECYCLE_TIMEOUT_SECONDS = 300.0
CLEAR_RECYCLE_POLL_SECONDS = 5.0
class MaintenanceConfirmParams(BaseModel):
    """破坏性手动任务的显式确认参数（与 115 的清理任务同一套约定）。"""

    model_config = ConfigDict(extra="forbid")

    confirm: Literal[True]


class _Progress:
    def __init__(self, reporter: Any | None) -> None:
        self.reporter = reporter
        self.text = "准备"
        self.detail = ""
        self.current = 0
        self.total = 0
        self._last_report = float("-inf")

    def __call__(self, *, text: str | None = None, detail: str | None = None,
                 current: int | None = None, total: int | None = None,
                 summary: dict[str, int] | None = None, force: bool = False) -> None:
        stage_changed = text is not None and text != self.text
        if text is not None:
            self.text = text
        if detail is not None:
            self.detail = detail
        elif stage_changed:
            self.detail = ""
        if current is not None:
            self.current = current
        if total is not None:
            self.total = total
        should_force = (
            force
            or stage_changed
            or (self.total > 0 and self.current == self.total)
        )
        now = time.monotonic()
        if not should_force and now - self._last_report < 2.0:
            return
        self._last_report = now
        if self.reporter is None:
            return
        # 宿主 TaskRunReporter 只持久化 text/current/total/summary_patch，detail 拼进 text 才能展示到前端。
        display_text = f"{self.text} · {self.detail}" if self.detail else self.text
        payload: dict[str, Any] = {
            "text": display_text,
            "current": self.current,
            "total": self.total,
        }
        if summary is not None:
            payload["summary_patch"] = dict(summary)
        if should_force:
            payload["force"] = True
        self.reporter.progress_callback(payload)


def clear_recycle_bin(reporter: Any | None, params: dict[str, Any] | None) -> dict[str, int]:
    """清空所有光鸭媒体库账号的回收站。"""

    _require_confirmation(params)
    progress = _Progress(reporter)
    stats = {"libraries": 0, "entries_before": 0, "cleared_libraries": 0, "failed_libraries": 0}
    libraries = _load_media_libraries()
    stats["libraries"] = len(libraries)
    for index, library in enumerate(libraries, 1):
        progress(text="清理回收站", detail=f"媒体库 {index}/{len(libraries)}（ID {library.id}）", force=True)
        try:
            refresh_token = _library_token(library)
            with GuangyapanClient(refresh_token) as client:
                before = client.recycle_bin_total()
                stats["entries_before"] += before
                if before == 0:
                    logger.info("光鸭回收站清理跳过（已为空）library_id={}", library.id)
                    continue
                client.clear_recycle_bin()
                if not _wait_recycle_bin_empty(client):
                    raise GuangyapanError("光鸭回收站清空超时")
                stats["cleared_libraries"] += 1
                logger.info("光鸭回收站已清空 library_id={} entries={}", library.id, before)
        except (GuangyapanError, TypeError, ValueError) as exc:
            stats["failed_libraries"] += 1
            logger.warning(
                "光鸭回收站清理失败 library_id={} error_type={} reason={}",
                library.id,
                type(exc).__name__,
                safe_error_message(exc),
            )
        progress(summary=stats, force=True)
    progress(
        text=f"回收站清理结束：清空 {stats['cleared_libraries']} 个库，失败 {stats['failed_libraries']} 个",
        force=True,
    )
    logger.info("光鸭回收站清理完成 stats={}", stats)
    return stats


def cleanup_empty_media_dirs(reporter: Any | None, params: dict[str, Any] | None) -> dict[str, int]:
    """删除媒体目录下的空子目录（保留媒体目录本身）。"""

    _require_confirmation(params)
    progress = _Progress(reporter)
    stats = {
        "libraries": 0,
        "scanned_directories": 0,
        "deleted_directories": 0,
        "skipped_directories": 0,
        "failed_libraries": 0,
    }
    libraries = _load_media_libraries()
    stats["libraries"] = len(libraries)
    for index, library in enumerate(libraries, 1):
        progress(text="扫描空目录", detail=f"媒体库 {index}/{len(libraries)}（ID {library.id}）", force=True)
        try:
            refresh_token, media_root_id = _library_config(library)
            with GuangyapanClient(refresh_token) as client:
                progress(text="扫描空目录", detail="正在读取媒体库快照", force=True)
                before = load_library_tree(
                    client,
                    progress_callback=lambda current, _total: progress(
                        text="扫描空目录", current=current, total=0
                    ),
                    validate_root_ids=(media_root_id,),
                )
                before_empty, nested_skipped = before.empty_directory_summary(media_root_id)
                if not before_empty:
                    stats["scanned_directories"] += before.directory_count(media_root_id)
                    stats["skipped_directories"] += nested_skipped
                    progress(summary=stats, force=True)
                    continue
                progress(text="复核空目录", detail="正在读取第二份媒体库快照", force=True)
                after = load_library_tree(
                    client,
                    progress_callback=lambda current, _total: progress(
                        text="复核空目录", current=current, total=0
                    ),
                    validate_root_ids=(media_root_id,),
                )
                after_empty = after.empty_directory_ids(media_root_id)
                candidates = sorted(before_empty & after_empty)
                stats["scanned_directories"] += after.directory_count(media_root_id)
                stats["skipped_directories"] += nested_skipped + len(before_empty - after_empty)
                total = len(candidates)
                done = 0
                for chunk in _chunks(candidates, DELETE_BATCH_LIMIT):
                    progress(text="删除空目录", current=done, total=total, force=True)
                    client.wait_task(client.delete_files(chunk))
                    for directory_id in chunk:
                        logger.info(
                            "光鸭空目录清理已删除 library_id={} directory_id={}",
                            library.id,
                            directory_id,
                        )
                    stats["deleted_directories"] += len(chunk)
                    done += len(chunk)
                    progress(current=done, total=total, force=True)
        except (GuangyapanError, TypeError, ValueError) as exc:
            stats["failed_libraries"] += 1
            logger.warning(
                "光鸭空目录清理失败 library_id={} error_type={} reason={}",
                library.id,
                type(exc).__name__,
                safe_error_message(exc),
            )
        progress(summary=stats, force=True)
    progress(
        text=(
            f"空目录清理结束：扫描 {stats['scanned_directories']} 个目录，"
            f"删除 {stats['deleted_directories']} 个，保留 {stats['skipped_directories']} 个，"
            f"失败媒体库 {stats['failed_libraries']} 个"
        ),
        force=True,
    )
    logger.info("光鸭空目录清理完成 stats={}", stats)
    return stats


def _wait_recycle_bin_empty(client: GuangyapanClient) -> bool:
    deadline = time.monotonic() + CLEAR_RECYCLE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(CLEAR_RECYCLE_POLL_SECONDS)
        if client.recycle_bin_total() == 0:
            return True
    return False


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


def _library_config(library: Any) -> tuple[str, str]:
    config = library.provider_config
    if not isinstance(config, dict):
        raise TypeError(f"光鸭媒体库配置无效 library_id={library.id}")
    refresh_token = config.get("refresh_token")
    media_root_id = config.get("media_root_id")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise ValueError(f"光鸭媒体库缺少 refresh_token library_id={library.id}")
    if not isinstance(media_root_id, str) or not media_root_id:
        raise ValueError(f"光鸭媒体库缺少媒体目录 library_id={library.id}")
    return refresh_token, media_root_id


def _library_token(library: Any) -> str:
    config = library.provider_config
    if not isinstance(config, dict):
        raise TypeError(f"光鸭媒体库配置无效 library_id={library.id}")
    refresh_token = config.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise ValueError(f"光鸭媒体库缺少 refresh_token library_id={library.id}")
    return refresh_token


def _require_confirmation(params: dict[str, Any] | None) -> None:
    MaintenanceConfirmParams.model_validate(params or {})


def _chunks(values: list[str], size: int):
    for start in range(0, len(values), size):
        yield values[start : start + size]


def has_pending_imported_downloads(*, data_dir: Path) -> bool:
    """只读探测是否存在尚未清理的已导入光鸭下载任务；journal 为空时跳过数据库查询。"""
    libraries = _load_media_libraries()
    if not libraries:
        return False
    base_dir = Path(data_dir)
    for library in libraries:
        config = library.provider_config if isinstance(library.provider_config, dict) else {}
        if not str(config.get("downloads_root_id") or "").strip():
            continue
        journal = OperationJournal(base_dir, namespace=f"downloads-{library.id}")
        records = journal.items()
        if not records:
            continue
        for task in _load_completed_download_tasks(library.id):
            remote_id = str(task.remote_id or "").strip()
            if not remote_id:
                continue
            journal_key, record = _match_journal_record(records, remote_id)
            if record is not None and journal_key:
                return True
    return False


def _download_cleanup_detail(stats: dict[str, int]) -> str:
    return (
        f"已清理 {stats['deleted_tasks']} · 目录 {stats['deleted_directories']} · "
        f"失败 {stats['failed_tasks']}"
    )


def cleanup_imported_downloads(
    reporter: Any | None,
    params: dict[str, Any] | None,
    *,
    data_dir: Path,
    require_confirm: bool = False,
) -> dict[str, int]:
    """清理已导入完成的光鸭云添加任务及其保存目录（保留宿主下载台账）。"""
    if require_confirm:
        _require_confirmation(params)
    progress = _Progress(reporter)
    progress(text="读取媒体库", current=0, total=0, force=True)
    libraries = _load_media_libraries()
    stats = {
        "libraries": len(libraries),
        "checked_tasks": 0,
        "deleted_tasks": 0,
        "deleted_directories": 0,
        "failed_tasks": 0,
        "failed_libraries": 0,
    }
    processed_total = 0
    base_dir = Path(data_dir)
    for index, library in enumerate(libraries, 1):
        config = library.provider_config if isinstance(library.provider_config, dict) else {}
        downloads_root_id = str(config.get("downloads_root_id") or "").strip()
        if not downloads_root_id:
            continue
        journal = OperationJournal(base_dir, namespace=f"downloads-{library.id}")
        records = journal.items()
        if not records:
            continue
        matched: list[tuple[int, str, str, dict[str, Any]]] = []
        seen_keys: set[str] = set()
        for task in _load_completed_download_tasks(library.id):
            remote_id = str(task.remote_id or "").strip()
            if not remote_id:
                continue
            journal_key, record = _match_journal_record(records, remote_id)
            if record is None or not journal_key or journal_key in seen_keys:
                continue
            seen_keys.add(journal_key)
            matched.append((int(task.id), remote_id, journal_key, record))
        if not matched:
            continue
        stats["checked_tasks"] += len(matched)
        library_prefix = f"媒体库 {index}/{len(libraries)}（ID {library.id}）· "
        media_root_id = str(config.get("media_root_id") or "").strip()
        protected_ids = {"", "0", downloads_root_id}
        if media_root_id:
            protected_ids.add(media_root_id)
        # 仍有其它未进入本轮清理的下载任务共用同一保存目录时，只删当前任务记录、不删目录。
        shared_dir_ids = {
            record["dir_id"].strip()
            for key, record in records.items()
            if key not in seen_keys
            and isinstance(record.get("dir_id"), str)
            and record["dir_id"].strip()
        }
        try:
            refresh_token = _library_token(library)
            with GuangyapanClient(refresh_token) as client:
                progress(
                    text=f"{library_prefix}阶段 1/2 · 扫描下载目录",
                    detail="正在读取下载根目录",
                    current=0,
                    total=0,
                    summary=stats,
                    force=True,
                )
                child_dir_ids = _list_child_dir_ids(client, downloads_root_id)
                progress(
                    text=f"{library_prefix}阶段 1/2 · 扫描下载目录",
                    detail=f"已发现 {len(child_dir_ids)} 个子目录",
                    current=len(child_dir_ids),
                    total=len(child_dir_ids),
                    force=True,
                )
                deleted_dir_ids: set[str] = set()
                total_matched = len(matched)
                progress(
                    text=f"{library_prefix}阶段 2/2 · 清理已导入任务",
                    detail=_download_cleanup_detail(stats),
                    current=0,
                    total=total_matched,
                    summary=stats,
                    force=True,
                )
                for processed, (task_id, remote_id, journal_key, record) in enumerate(
                    matched, 1
                ):
                    cloud_task_id = str(record.get("task_id") or "").strip()
                    raw_dir_id = record.get("dir_id")
                    directory_id = (
                        raw_dir_id.strip() if isinstance(raw_dir_id, str) else ""
                    )
                    if directory_id in protected_ids:
                        if directory_id:
                            logger.warning(
                                "光鸭已导入下载清理跳过受保护目录 library_id={} task_id={} dir_id={}",
                                library.id,
                                task_id,
                                directory_id,
                            )
                        directory_id = ""
                    elif directory_id not in child_dir_ids:
                        logger.warning(
                            "光鸭已导入下载清理跳过非下载根直接子目录 library_id={} task_id={} dir_id={}",
                            library.id,
                            task_id,
                            directory_id,
                        )
                        directory_id = ""
                    elif directory_id in shared_dir_ids:
                        logger.info(
                            "光鸭已导入下载清理跳过共享任务目录 library_id={} task_id={} dir_id={}",
                            library.id,
                            task_id,
                            directory_id,
                        )
                        directory_id = ""
                    try:
                        deleted_dir = False
                        if directory_id and directory_id not in deleted_dir_ids:
                            try:
                                client.delete_files_permanently([directory_id])
                                deleted_dir = True
                                deleted_dir_ids.add(directory_id)
                            except GuangyapanNotFoundError:
                                pass
                        deleted_cloud_task = False
                        if cloud_task_id:
                            try:
                                client.cloud_delete_tasks([cloud_task_id])
                                deleted_cloud_task = True
                            except GuangyapanNotFoundError:
                                pass
                    except (GuangyapanAuthError, GuangyapanRateLimitError):
                        raise
                    except GuangyapanError as exc:
                        stats["failed_tasks"] += 1
                        logger.warning(
                            "光鸭已导入下载清理失败 library_id={} task_id={} key={} error_type={} reason={}",
                            library.id,
                            task_id,
                            journal_key,
                            type(exc).__name__,
                            safe_error_message(exc),
                        )
                    else:
                        journal.remove(journal_key)
                        if deleted_cloud_task or deleted_dir:
                            stats["deleted_tasks"] += 1
                        if deleted_dir:
                            stats["deleted_directories"] += 1
                        logger.info(
                            "光鸭已导入下载已清理 library_id={} task_id={} remote_id={} dir_id={}",
                            library.id,
                            task_id,
                            remote_id,
                            directory_id or None,
                        )
                    processed_total += 1
                    progress(
                        current=processed,
                        total=total_matched,
                        detail=_download_cleanup_detail(stats),
                        summary=stats,
                    )
        except (GuangyapanError, TypeError, ValueError) as exc:
            stats["failed_libraries"] += 1
            logger.warning(
                "光鸭已导入下载清理媒体库失败 library_id={} error_type={} reason={}",
                library.id,
                type(exc).__name__,
                safe_error_message(exc),
            )
    remaining_tasks = max(0, stats["checked_tasks"] - processed_total)
    final_text = (
        f"光鸭已导入下载清理完成：检查 {stats['checked_tasks']} 个，"
        f"清理 {stats['deleted_tasks']} 个（目录 {stats['deleted_directories']} 个），"
        f"失败 {stats['failed_tasks']} 个"
    )
    if remaining_tasks > 0:
        final_text += f"，未处理 {remaining_tasks} 个"
    if stats["failed_libraries"] > 0:
        final_text += f"，失败媒体库 {stats['failed_libraries']} 个"
    progress(
        text=final_text,
        current=processed_total,
        total=stats["checked_tasks"],
        summary=stats,
        force=True,
    )
    return stats


def _load_completed_download_tasks(library_id: int) -> tuple[Any, ...]:
    from src.model import DownloadClient, DownloadTask

    return tuple(
        DownloadTask.select(DownloadTask.id, DownloadTask.remote_id)
        .join(DownloadClient)
        .where(
            (DownloadClient.library == library_id)
            & (DownloadTask.state == "completed")
            & (DownloadTask.import_status == "completed")
        )
        .order_by(DownloadTask.id.asc())
    )


def _match_journal_record(
    records: dict[str, dict[str, Any]],
    remote_id: str,
) -> tuple[str, dict[str, Any] | None]:
    record = records.get(remote_id)
    if record is not None:
        return remote_id, record
    for key, candidate in records.items():
        if str(candidate.get("remote_id") or "") == remote_id:
            return key, candidate
        if str(candidate.get("task_id") or "") == remote_id:
            return key, candidate
        if str(candidate.get("resource_key") or "") == remote_id:
            return key, candidate
    try:
        legacy_key = _canonical_btih(remote_id)
    except ValueError:
        return "", None
    return legacy_key, records.get(legacy_key)
