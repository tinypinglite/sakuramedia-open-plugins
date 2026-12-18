"""SakuraMedia MGStage metadata plugin package."""

from .plugin import register
from .settings import Settings

__all__ = ["Settings", "register"]
