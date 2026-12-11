from __future__ import annotations

from typing import Any


class FakeI18n:
    def __init__(self, locale: str = "zh-CN") -> None:
        self.locale = locale

    def t(self, key: str, default: str | None = None, **params: Any) -> str:
        return default if default is not None else key
