"""番号到 JavDB ID 的跨进程缓存。"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .state import exclusive_file_lock, read_json, write_json_atomic
from .utils import normalize_movie_number

CACHE_VERSION = 1


class JavdbIdCache:
    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], float] = time.time,
    ):
        self.path = path
        self.lock_path = path.with_suffix(".lock")
        self._clock = clock
        self._thread_lock = threading.RLock()

    def get(self, movie_number: str) -> str | None:
        key = normalize_movie_number(movie_number)
        if not key:
            return None
        payload = read_json(self.path)
        item = self._items(payload).get(key)
        if not isinstance(item, dict):
            return None
        javdb_id = item.get("javdb_id")
        if not isinstance(javdb_id, str) or not javdb_id:
            return None
        return javdb_id

    def set(self, movie_number: str, javdb_id: str) -> None:
        key = normalize_movie_number(movie_number)
        if not key or not javdb_id:
            return
        with self._thread_lock:
            try:
                with exclusive_file_lock(self.lock_path):
                    items = self._items(read_json(self.path))
                    items[key] = {
                        "javdb_id": javdb_id,
                        "updated_at": self._clock(),
                    }
                    self._write_items(items)
            except TimeoutError:
                return

    def invalidate(self, movie_number: str) -> None:
        key = normalize_movie_number(movie_number)
        if not key:
            return
        with self._thread_lock:
            try:
                with exclusive_file_lock(self.lock_path):
                    items = self._items(read_json(self.path))
                    if key not in items:
                        return
                    items.pop(key, None)
                    self._write_items(items)
            except TimeoutError:
                return

    @staticmethod
    def _items(payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict) or payload.get("version") != CACHE_VERSION:
            return {}
        items = payload.get("items")
        return dict(items) if isinstance(items, dict) else {}

    def _write_items(self, items: dict[str, Any]) -> None:
        write_json_atomic(
            self.path,
            {
                "version": CACHE_VERSION,
                "items": items,
            },
        )
