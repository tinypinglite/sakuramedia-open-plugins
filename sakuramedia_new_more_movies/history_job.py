"""DMM 历史热门影片补库任务：刷新本地 SQLite 清单，并按每日上限细水长流导入。"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from src.plugins import PluginContext, normalize_movie_number
from src.plugins.types import ImageDownloadError

from .dmm_client import DMM_PAGE_SIZE, DmmHistoryClient
from .history_store import DmmHistoryStore
from .progress import SyncProgress
from .settings import Settings
from .translations import Translator

# 连续导入失败达到该次数时熔断本轮，避免元数据源断网/风控时把剩余队列全刷成失败。
MAX_CONSECUTIVE_IMPORT_FAILURES = 20


def _failed_total(stats: dict[str, int]) -> int:
    return (
        stats["image_failed"]
        + stats["import_failed"]
        + stats["page_failed"]
    )


def _summary_snapshot(stats: dict[str, int], *, pending: int) -> dict[str, int]:
    return {
        "pages": stats["pages"],
        "fetched": stats["fetched"],
        "unparsed": stats["unparsed"],
        "catalog_total": stats["catalog_total"],
        "existing_marked": stats["existing_marked"],
        "processed": stats["processed"],
        "succeeded": stats["imported"],
        "imported": stats["imported"],
        "skipped": stats["skipped"],
        "image_failed": stats["image_failed"],
        "import_failed": stats["import_failed"],
        "page_failed": stats["page_failed"],
        "failed": _failed_total(stats),
        "pending": max(0, pending),
    }


def _refresh_catalog(
    *,
    store: DmmHistoryStore,
    settings: Settings,
    translator: Translator,
    progress: SyncProgress,
    logger: Any,
    stats: dict[str, int],
    client_factory: Callable[[], DmmHistoryClient],
    sleep: Callable[[float], None],
    wall_clock: Callable[[], float],
) -> None:
    target = settings.dmm_max_items
    progress.emit(
        translator.t("progress.dmm.refresh.start", target=target),
        current=0,
        total=target,
        summary=_summary_snapshot(stats, pending=0),
        force=True,
    )

    first_error: Exception | None = None
    offset = 0
    client = client_factory()
    try:
        while offset < target:
            limit = min(DMM_PAGE_SIZE, target - offset)
            progress.emit(
                translator.t(
                    "progress.dmm.refresh.fetching",
                    current=stats["fetched"],
                    total=target,
                    offset=offset,
                ),
                current=stats["fetched"],
                total=target,
                summary=_summary_snapshot(stats, pending=0),
            )
            try:
                page = client.fetch_page(offset=offset, limit=limit)
            except Exception as exc:
                stats["page_failed"] += 1
                logger.warning(
                    "DMM 历史列表抓取失败 offset={} limit={} error={}",
                    offset,
                    limit,
                    exc,
                )
                if stats["pages"] == 0:
                    first_error = exc
                break

            if page.raw_count == 0:
                break

            stats["pages"] += 1
            stats["fetched"] += page.raw_count
            stats["unparsed"] += page.unparsed_count
            store.upsert_items(page.items, now=wall_clock())
            stats["catalog_total"] = store.count_total()

            progress.emit(
                translator.t(
                    "progress.dmm.refresh.progress",
                    current=min(stats["fetched"], target),
                    total=target,
                    catalog_total=stats["catalog_total"],
                    unparsed=stats["unparsed"],
                ),
                current=min(stats["fetched"], target),
                total=target,
                summary=_summary_snapshot(stats, pending=0),
            )

            offset += page.raw_count
            if page.raw_count < limit:
                break
            if offset < target and settings.dmm_page_delay_seconds > 0:
                sleep(settings.dmm_page_delay_seconds)
    finally:
        client.close()

    if stats["pages"] == 0 and first_error is not None:
        if store.count_total() == 0:
            raise first_error
        logger.warning(
            "DMM 清单刷新首请求失败，回退继续消费本地已有清单 catalog_total={}",
            store.count_total(),
        )
    elif stats["page_failed"] == 0:
        store.mark_refreshed(max_items=target, now=wall_clock())

    stats["catalog_total"] = store.count_total()
    progress.emit(
        translator.t(
            "progress.dmm.refresh.done",
            current=min(stats["fetched"], target),
            total=target,
            catalog_total=stats["catalog_total"],
            unparsed=stats["unparsed"],
            page_failed=stats["page_failed"],
        ),
        current=min(stats["fetched"], target),
        total=target,
        summary=_summary_snapshot(stats, pending=0),
        force=True,
    )


def run_dmm_history_sync(
    *,
    context: PluginContext,
    settings: Settings,
    store: DmmHistoryStore,
    reporter: Any,
    client_factory: Callable[[], DmmHistoryClient] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    max_consecutive_failures: int = MAX_CONSECUTIVE_IMPORT_FAILURES,
) -> dict[str, Any]:
    """执行 DMM 历史热门影片两阶段补库：刷新清单 → 按日配额导入。"""
    logger = context.get_task_logger("more-movies-dmm-history")
    if not settings.dmm_history_enabled:
        logger.info("DMM 历史热门影片补库任务已关闭")
        return {"status": "skipped", "reason": "disabled"}

    translator = Translator(getattr(context, "i18n", None))
    progress = SyncProgress(reporter, logger, clock=clock)
    store.ensure_ready()

    stats: dict[str, int] = {
        "pages": 0,
        "fetched": 0,
        "unparsed": 0,
        "catalog_total": store.count_total(),
        "existing_marked": 0,
        "processed": 0,
        "imported": 0,
        "skipped": 0,
        "image_failed": 0,
        "import_failed": 0,
        "page_failed": 0,
    }

    if client_factory is None:

        def client_factory() -> DmmHistoryClient:
            return DmmHistoryClient(
                timeout_seconds=settings.timeout_seconds,
                max_retries=settings.max_retries,
                sleep=sleep,
            )

    # 阶段 1/2：按刷新周期拉取 DMM 历史收藏榜清单并写入本地 SQLite。
    now = wall_clock()
    if store.needs_refresh(
        max_items=settings.dmm_max_items,
        refresh_interval_days=settings.dmm_refresh_interval_days,
        now=now,
    ):
        _refresh_catalog(
            store=store,
            settings=settings,
            translator=translator,
            progress=progress,
            logger=logger,
            stats=stats,
            client_factory=client_factory,
            sleep=sleep,
            wall_clock=wall_clock,
        )
    else:
        progress.emit(
            translator.t(
                "progress.dmm.refresh.reused",
                catalog_total=stats["catalog_total"],
            ),
            current=stats["catalog_total"],
            total=stats["catalog_total"],
            summary=_summary_snapshot(stats, pending=0),
            force=True,
        )

    # 对照宿主已入库番号，已入库的直接标记跳过，不占用今日配额。
    existing_keys = {
        normalize_movie_number(number)
        for number in context.list_existing_movie_numbers()
    }
    stats["existing_marked"] = store.mark_existing_imported(
        existing_keys,
        now=wall_clock(),
    )

    candidates = store.list_candidates(
        limit=settings.dmm_daily_import_limit,
        min_bookmark_count=settings.dmm_min_bookmark_count,
        failed_retry_days=settings.dmm_failed_retry_days,
        now=wall_clock(),
    )
    total_candidates = len(candidates)

    # 阶段 2/2：按收藏数从高到低逐条导入，最多尝试 dmm_daily_import_limit 部。
    progress.emit(
        translator.t(
            "progress.dmm.import.start",
            total=total_candidates,
            catalog_total=stats["catalog_total"],
        ),
        current=0,
        total=total_candidates,
        summary=_summary_snapshot(stats, pending=total_candidates),
        force=True,
    )

    consecutive_failures = 0
    aborted_reason: str | None = None

    for index, movie in enumerate(candidates, start=1):
        pending_before = total_candidates - stats["processed"]
        progress.emit(
            translator.t(
                "progress.dmm.import.item",
                current=stats["processed"],
                total=total_candidates,
                number=movie.movie_number,
                succeeded=stats["imported"],
                failed=_failed_total(stats),
            ),
            current=stats["processed"],
            total=total_candidates,
            summary=_summary_snapshot(stats, pending=pending_before),
        )
        if movie.movie_number_key in existing_keys:
            store.mark_imported(movie.movie_number_key, now=wall_clock())
            stats["skipped"] += 1
            stats["processed"] = index
            continue

        try:
            context.import_movie_by_number(movie.movie_number)
        except Exception as exc:
            if isinstance(exc, ImageDownloadError):
                stats["image_failed"] += 1
            else:
                stats["import_failed"] += 1
            consecutive_failures += 1
            store.mark_failed(
                movie.movie_number_key,
                str(exc),
                now=wall_clock(),
            )
            logger.warning(
                "DMM 历史影片入库失败 number={} cid={} bookmark={} error={}",
                movie.movie_number,
                movie.cid,
                movie.bookmark_count,
                exc,
            )
        else:
            consecutive_failures = 0
            stats["imported"] += 1
            existing_keys.add(movie.movie_number_key)
            store.mark_imported(movie.movie_number_key, now=wall_clock())
        finally:
            stats["processed"] = index

        pending_after = total_candidates - stats["processed"]
        progress.emit(
            translator.t(
                "progress.dmm.import.progress",
                current=stats["processed"],
                total=total_candidates,
                succeeded=stats["imported"],
                failed=_failed_total(stats),
            ),
            current=stats["processed"],
            total=total_candidates,
            summary=_summary_snapshot(stats, pending=pending_after),
        )

        if (
            max_consecutive_failures > 0
            and consecutive_failures >= max_consecutive_failures
        ):
            aborted_reason = "consecutive_failures"
            logger.warning(
                "DMM 历史补库连续失败 {} 次，提前结束本轮",
                consecutive_failures,
            )
            break

    remaining = store.count_eligible_remaining(
        min_bookmark_count=settings.dmm_min_bookmark_count,
        failed_retry_days=settings.dmm_failed_retry_days,
        now=wall_clock(),
    )
    final_summary = _summary_snapshot(stats, pending=remaining)
    done_key = (
        "progress.dmm.import.aborted"
        if aborted_reason is not None
        else (
            "progress.dmm.import.done_with_pending"
            if remaining > 0
            else "progress.dmm.import.done"
        )
    )
    progress.emit(
        translator.t(
            done_key,
            current=stats["processed"],
            total=total_candidates,
            succeeded=final_summary["succeeded"],
            failed=final_summary["failed"],
            pending=remaining,
        ),
        current=stats["processed"],
        total=total_candidates,
        summary=final_summary,
        force=True,
    )

    result: dict[str, Any] = {
        **final_summary,
        "status": "ok",
    }
    if aborted_reason is not None:
        result["aborted_reason"] = aborted_reason
    logger.info("DMM 历史影片补库完成 stats={}", result)
    return result
