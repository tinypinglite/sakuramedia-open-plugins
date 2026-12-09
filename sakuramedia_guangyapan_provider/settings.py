from pydantic import BaseModel, ConfigDict, Field


class GuangyapanProviderSettings(BaseModel):
    """光鸭云盘插件私有配置（plugins.settings.sakuramedia_guangyapan_provider）。"""

    model_config = ConfigDict(extra="forbid")

    auto_delete_after_import: bool = Field(
        default=False,
        title="导入成功后自动删除下载目录",
        description=(
            "开启后，光鸭云添加任务全部导入成功时（包含此前已导入完成的历史任务），"
            "自动删除光鸭云添加任务并永久删除该任务的保存目录（绕过回收站；保留 SakuraMedia 下载记录；"
            "修改后需重启容器生效）"
        ),
    )
