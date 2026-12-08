"""无宿主依赖的小工具。"""

from __future__ import annotations

import re
from typing import Any


def normalize_movie_number(value: Any) -> str:
    """按番号比较用的紧凑形式归一化。"""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
