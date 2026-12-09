"""SakuraMedia 光鸭云盘 Provider 插件。"""

from .plugin import register
from .settings import GuangyapanProviderSettings

__all__ = ["GuangyapanProviderSettings", "register"]
