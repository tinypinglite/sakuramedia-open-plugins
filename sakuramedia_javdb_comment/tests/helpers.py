from __future__ import annotations

import base64
import json
from typing import Any


class FakeI18n:
    def t(self, key: str, default: str | None = None, **params: Any) -> str:
        template = default if default is not None else key
        try:
            return template.format(**params)
        except (KeyError, ValueError):
            return template


class FakeClock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def jwt_with_exp(exp: float) -> str:
    header = _b64({"alg": "none", "typ": "JWT"})
    payload = _b64({"exp": exp})
    return f"{header}.{payload}.signature"


def _b64(value: dict[str, Any]) -> str:
    raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
