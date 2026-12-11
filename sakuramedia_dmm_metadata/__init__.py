"""SakuraMedia DMM / FANZA metadata source plugin."""

from .plugin import register
from .settings import Settings

__all__ = ["Settings", "register"]
