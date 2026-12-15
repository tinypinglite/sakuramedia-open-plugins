from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Cloud115ProviderSettings(BaseModel):
    """115 插件私有配置（plugins.settings.sakuramedia_115_provider）。"""

    model_config = ConfigDict(extra="forbid")

    auto_delete_after_import: bool = Field(
        default=False,
        title="导入成功后自动删除下载目录",
        description=(
            "开启后，115 离线下载任务全部导入成功时（包含此前已导入完成的历史任务），"
            "自动删除 115 离线任务及该任务的保存目录（保留 SakuraMedia 下载记录；修改后需重启容器生效）"
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _drop_deprecated_hls_setting(cls, data: Any) -> Any:
        # 兼容升级：旧版配置里可能残留已废弃的 thumbnail_hls_max_workers；
        # 宿主传入的 context.settings 为 MappingProxyType，这里需按 Mapping 判断。
        if isinstance(data, Mapping) and "thumbnail_hls_max_workers" in data:
            return {k: v for k, v in data.items() if k != "thumbnail_hls_max_workers"}
        return data
