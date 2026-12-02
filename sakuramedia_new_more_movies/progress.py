"""任务进度汇报：2 秒节流更新进度，10 秒节流写日志，阶段边界强制上报。"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any


class SyncProgress:
    """按插件进度规范封装阶段内节流与累计摘要上报。"""

    def __init__(
        self,
        reporter: Any,
        logger: Any,
        *,
        throttle_seconds: float = 2.0,
        log_interval_seconds: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.reporter = reporter
        self.logger = logger
        self.throttle_seconds = throttle_seconds
        self.log_interval_seconds = log_interval_seconds
        self._clock = clock
        self._summary: dict[str, Any] = {}
        self._last_emit = float("-inf")
        self._last_log = float("-inf")

    def emit(
        self,
        text_value: str,
        *,
        current: int = 0,
        total: int = 0,
        summary: dict[str, Any] | None = None,
        force: bool = False,
    ) -> None:
        if summary is not None:
            self._summary = dict(summary)
        now = self._clock()
        if not force and now - self._last_emit < self.throttle_seconds:
            return
        self._last_emit = now

        clipped = text_value[:255]
        if force or now - self._last_log >= self.log_interval_seconds:
            self.logger.info(clipped)
            self._last_log = now

        payload = {
            "text": clipped,
            "current": current,
            "total": total,
            "summary_patch": dict(self._summary),
        }
        callback = getattr(self.reporter, "progress_callback", None)
        if callback is not None:
            callback(payload)
            return
        emit = getattr(self.reporter, "emit", None)
        if emit is not None:
            emit(**payload)
