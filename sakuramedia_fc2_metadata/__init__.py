"""SakuraMedia FC2 official metadata source plugin."""

from .plugin import register
from .settings import Settings

__all__ = ["Settings", "register"]
