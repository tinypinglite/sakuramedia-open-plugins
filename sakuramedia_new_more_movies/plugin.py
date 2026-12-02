"""SakuraMedia 更多影片插件注册入口。"""

from __future__ import annotations

import json
from pathlib import Path

from src.plugins import HOST_API_VERSION, PluginContext, PluginRegistration

from .settings import Settings
from .sync_job import build_jobs
from .translations import text, text_map

MANIFEST = json.loads(
    (Path(__file__).resolve().parent / "manifest.json").read_text(encoding="utf-8")
)
PLUGIN_ID = str(MANIFEST["plugin_id"])
VERSION = str(MANIFEST["version"])
DISPLAY_NAME = text("manifest.display_name")
DISPLAY_NAME_I18N = text_map("manifest.display_name")


def register(context: PluginContext) -> PluginRegistration:
    """装配定时任务；加载阶段不访问网络或数据库。"""
    settings = Settings.model_validate(dict(context.settings))
    return PluginRegistration(
        plugin_id=PLUGIN_ID,
        display_name=DISPLAY_NAME,
        display_name_i18n=DISPLAY_NAME_I18N,
        version=VERSION,
        host_api_version=HOST_API_VERSION,
        jobs=build_jobs(context, settings),
    )
