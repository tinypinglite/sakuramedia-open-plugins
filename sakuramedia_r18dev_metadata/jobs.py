"""R18.dev 离线元数据集定时检查与手动同步任务。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.scheduler.contracts import JobDefinition

from .dataset import DatasetSyncService
from .translations import text_map

if TYPE_CHECKING:
    from .actor_sync import R18DevActorIndex


def build_jobs(
    sync_service: DatasetSyncService,
    *,
    actor_index: R18DevActorIndex | None = None,
) -> tuple[JobDefinition, ...]:
    """声明每日定时检查与手动同步数据集任务。"""

    def run_sync(reporter: Any, _params: dict[str, Any]) -> dict[str, Any]:
        result = sync_service.sync(reporter=reporter)
        if actor_index is not None:
            actor_index.ensure_current()
        return result

    return (
        JobDefinition(
            task_key="sakuramedia_r18dev_metadata_sync_dataset",
            log_name="r18dev-dataset-sync",
            cli_name="sync-r18dev-dataset",
            cli_help="检查并同步 R18.dev 离线元数据集",
            cli_help_i18n=text_map("jobs.sync_dataset.help"),
            # 每日检查清单（约 500B）；上游仅每周二更新，无变化时跳过下载。
            default_cron="30 13 * * *",
            handler=run_sync,
        ),
    )
