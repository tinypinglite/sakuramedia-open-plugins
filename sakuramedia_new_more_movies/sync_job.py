"""更多影片定时同步任务：JavDB 有码追新 + DMM 历史热门补库。"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from src.plugins import PluginContext, normalize_movie_number
from src.plugins.types import ImageDownloadError
from src.scheduler.contracts import JobDefinition

from .client import PAGE_SIZE, CensoredMovieCard, JavdbCensoredListClient
from .history_job import run_dmm_history_sync
from .history_store import DmmHistoryStore
from .progress import SyncProgress
from .settings import Settings
from .translations import Translator, text, text_map


def _failed_total(stats: dict[str, int]) -> int:
    return (
        stats["image_failed"]
        + stats["import_failed"]
        + stats["page_failed"]
    )


def _summary_snapshot(stats: dict[str, int], *, pending: int) -> dict[str, int]:
    failed = _failed_total(stats)
    return {
        "pages": stats["pages"],
        "scanned": stats["scanned"],
        "discovered": stats["discovered"],
        "processed": stats["processed"],
        "succeeded": stats["imported"],
        "imported": stats["imported"],
        "skipped": stats["skipped"],
        "low_rating_count": stats["low_rating_count"],
        "image_failed": stats["image_failed"],
        "import_failed": stats["import_failed"],
        "page_failed": stats["page_failed"],
        "failed": failed,
        "pending": max(0, pending),
    }


def run_more_movies(
    *,
    context: PluginContext,
    settings: Settings,
    reporter: Any,
    client_factory: Callable[[], JavdbCensoredListClient] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """执行两阶段同步：阶段 1 扫描有码最新列表，阶段 2 导入达标影片。"""
    logger = context.get_task_logger("more-movies")
    translator = Translator(getattr(context, "i18n", None))
    progress = SyncProgress(reporter, logger, clock=clock)

    existing = {
        normalize_movie_number(number)
        for number in context.list_existing_movie_numbers()
    }
    stats: dict[str, int] = {
        "pages": 0,
        "scanned": 0,
        "discovered": 0,
        "processed": 0,
        "imported": 0,
        "skipped": 0,
        "low_rating_count": 0,
        "image_failed": 0,
        "import_failed": 0,
        "page_failed": 0,
    }

    if client_factory is None:

        def client_factory() -> JavdbCensoredListClient:
            return JavdbCensoredListClient(
                host=settings.host,
                timeout_seconds=settings.timeout_seconds,
                max_retries=settings.max_retries,
                sleep=sleep,
            )

    # 阶段 1/2：扫描列表（实际总条数未知，按规范保持 total=0，不伪造最大页数）。
    progress.emit(
        translator.t("progress.scan.start", max_pages=settings.max_pages),
        current=0,
        total=0,
        summary=_summary_snapshot(stats, pending=0),
        force=True,
    )

    candidates: list[CensoredMovieCard] = []
    seen_candidates: set[str] = set()
    first_page_error: Exception | None = None

    client = client_factory()
    try:
        for page in range(1, settings.max_pages + 1):
            progress.emit(
                translator.t(
                    "progress.scan.fetching",
                    page=page,
                    scanned=stats["scanned"],
                    discovered=stats["discovered"],
                ),
                current=stats["scanned"],
                total=0,
                summary=_summary_snapshot(stats, pending=stats["discovered"]),
            )
            try:
                page_data = client.fetch_page(page)
            except Exception as exc:
                stats["page_failed"] += 1
                logger.warning(
                    "JavDB 有码列表页抓取失败 host={} page={} error={}",
                    settings.host,
                    page,
                    exc,
                )
                if stats["pages"] == 0:
                    first_page_error = exc
                break

            if page_data.raw_count == 0:
                break

            stats["pages"] += 1
            for card in page_data.items:
                stats["scanned"] += 1
                number_key = normalize_movie_number(card.movie_number)
                if (
                    not number_key
                    or number_key in existing
                    or number_key in seen_candidates
                ):
                    stats["skipped"] += 1
                    continue
                if card.rating_count < settings.min_rating_count:
                    stats["low_rating_count"] += 1
                    continue
                seen_candidates.add(number_key)
                candidates.append(card)
                stats["discovered"] += 1

            progress.emit(
                translator.t(
                    "progress.scan.page_done",
                    page=page,
                    scanned=stats["scanned"],
                    discovered=stats["discovered"],
                    skipped=stats["skipped"],
                    low_rating_count=stats["low_rating_count"],
                ),
                current=stats["scanned"],
                total=0,
                summary=_summary_snapshot(stats, pending=stats["discovered"]),
            )

            if page_data.raw_count < PAGE_SIZE:
                break
            if page < settings.max_pages and settings.page_delay_seconds > 0:
                sleep(settings.page_delay_seconds)
    finally:
        client.close()

    if stats["pages"] == 0 and first_page_error is not None:
        raise first_page_error

    progress.emit(
        translator.t(
            "progress.scan.done",
            pages=stats["pages"],
            scanned=stats["scanned"],
            discovered=stats["discovered"],
            page_failed=stats["page_failed"],
        ),
        current=stats["scanned"],
        total=0,
        summary=_summary_snapshot(stats, pending=len(candidates)),
        force=True,
    )

    # 阶段 2/2：按发现顺序导入本地缺失且达标的影片。
    total_candidates = len(candidates)
    progress.emit(
        translator.t("progress.import.start", total=total_candidates),
        current=0,
        total=total_candidates,
        summary=_summary_snapshot(stats, pending=total_candidates),
        force=True,
    )

    for index, card in enumerate(candidates, start=1):
        pending_before = total_candidates - stats["processed"]
        progress.emit(
            translator.t(
                "progress.import.item",
                current=stats["processed"],
                total=total_candidates,
                number=card.movie_number,
                succeeded=stats["imported"],
                failed=_failed_total(stats),
            ),
            current=stats["processed"],
            total=total_candidates,
            summary=_summary_snapshot(stats, pending=pending_before),
        )
        try:
            context.import_movie_by_number(card.movie_number)
        except Exception as exc:
            if isinstance(exc, ImageDownloadError):
                stats["image_failed"] += 1
            else:
                stats["import_failed"] += 1
            logger.warning(
                "更多影片入库失败 number={} rating_count={} error={}",
                card.movie_number,
                card.rating_count,
                exc,
            )
        else:
            stats["imported"] += 1
            existing.add(normalize_movie_number(card.movie_number))
        finally:
            stats["processed"] = index

        pending_after = total_candidates - stats["processed"]
        progress.emit(
            translator.t(
                "progress.import.progress",
                current=stats["processed"],
                total=total_candidates,
                succeeded=stats["imported"],
                failed=_failed_total(stats),
            ),
            current=stats["processed"],
            total=total_candidates,
            summary=_summary_snapshot(stats, pending=pending_after),
        )

    final_summary = _summary_snapshot(stats, pending=0)
    progress.emit(
        translator.t(
            "progress.import.done",
            current=total_candidates,
            total=total_candidates,
            succeeded=final_summary["succeeded"],
            skipped=final_summary["skipped"],
            low_rating_count=final_summary["low_rating_count"],
            failed=final_summary["failed"],
        ),
        current=total_candidates,
        total=total_candidates,
        summary=final_summary,
        force=True,
    )

    result: dict[str, Any] = {**final_summary, "status": "ok"}
    logger.info("更多影片同步完成 stats={}", result)
    return result


def build_jobs(
    context: PluginContext,
    settings: Settings,
) -> tuple[JobDefinition, ...]:
    """注册 JavDB 追新与 DMM 历史补库两个定时任务。"""
    history_store = DmmHistoryStore(context.data_dir / "dmm_history.sqlite3")

    def run_sync(reporter: Any, _params: dict[str, Any]) -> dict[str, Any]:
        return run_more_movies(
            context=context,
            settings=settings,
            reporter=reporter,
        )

    def run_dmm_history(reporter: Any, _params: dict[str, Any]) -> dict[str, Any]:
        return run_dmm_history_sync(
            context=context,
            settings=settings,
            store=history_store,
            reporter=reporter,
        )

    return (
        JobDefinition(
            task_key="sakuramedia_new_more_movies_sync",
            log_name="new-more-movies-sync",
            cli_name="sync-new-more-movies",
            cli_help=text("jobs.sync.cli_help"),
            cli_help_i18n=text_map("jobs.sync.cli_help"),
            default_cron="0 6 * * *",
            handler=run_sync,
        ),
        JobDefinition(
            task_key="sakuramedia_new_more_movies_dmm_history",
            log_name="new-more-movies-dmm-history",
            cli_name="sync-new-more-movies-dmm-history",
            cli_help=text("jobs.dmm_history.cli_help"),
            cli_help_i18n=text_map("jobs.dmm_history.cli_help"),
            default_cron="0 4 * * *",
            handler=run_dmm_history,
        ),
    )
