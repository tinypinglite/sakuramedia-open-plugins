from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sakuramedia_new_more_movies.dmm_client import (
    DmmHistoryError,
    DmmHistoryItem,
    DmmHistoryPage,
)
from sakuramedia_new_more_movies.history_job import run_dmm_history_sync
from sakuramedia_new_more_movies.history_store import DmmHistoryStore
from sakuramedia_new_more_movies.settings import Settings
from src.plugins.types import ImageDownloadError


class _FakeLogger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def info(self, message: str, *args: Any) -> None:
        self.messages.append(message.format(*args) if args else message)

    def warning(self, message: str, *args: Any) -> None:
        self.messages.append(message.format(*args) if args else message)


class _FakeReporter:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def progress_callback(self, payload: dict[str, Any]) -> None:
        self.events.append(payload)


class _FakeContext:
    def __init__(
        self,
        *,
        existing: set[str] | None = None,
        failing_imports: dict[str, Exception] | None = None,
    ) -> None:
        self._existing = set(existing or ())
        self._failing_imports = dict(failing_imports or {})
        self.imported: list[str] = []
        self.logger = _FakeLogger()

    def get_task_logger(self, _name: str) -> _FakeLogger:
        return self.logger

    def list_existing_movie_numbers(self) -> set[str]:
        return set(self._existing)

    def import_movie_by_number(self, movie_number: str) -> Any:
        if movie_number in self._failing_imports:
            raise self._failing_imports[movie_number]
        self.imported.append(movie_number)
        self._existing.add(movie_number)
        return {"movie_number": movie_number}


class _FakeDmmClient:
    def __init__(self, pages: dict[int, DmmHistoryPage | Exception]) -> None:
        self._pages = pages
        self.calls: list[tuple[int, int]] = []
        self.closed = False

    def fetch_page(self, *, offset: int, limit: int) -> DmmHistoryPage:
        self.calls.append((offset, limit))
        result = self._pages.get(
            offset,
            DmmHistoryPage(items=(), raw_count=0, unparsed_count=0),
        )
        if isinstance(result, Exception):
            raise result
        return result

    def close(self) -> None:
        self.closed = True


def test_dmm_history_sync_persists_catalog_skips_existing_and_respects_daily_limit(
    tmp_path: Path,
) -> None:
    store = DmmHistoryStore(tmp_path / "dmm_history.sqlite3")
    page0 = DmmHistoryPage(
        items=(
            DmmHistoryItem("exist001", "EXIST-001", 90000, 500, 4.7, 1),
            DmmHistoryItem("sone00614", "SONE-614", 80000, 400, 4.6, 2),
            DmmHistoryItem("imgerr001", "IMG-001", 70000, 300, 4.5, 3),
            DmmHistoryItem("midv00700", "MIDV-700", 60000, 200, 4.4, 4),
            DmmHistoryItem("low00001", "LOW-001", 500, 10, 3.8, 5),
        ),
        raw_count=5,
        unparsed_count=1,
    )
    client = _FakeDmmClient({0: page0})
    context = _FakeContext(
        existing={"EXIST-001"},
        failing_imports={"IMG-001": ImageDownloadError("cover failed")},
    )
    reporter = _FakeReporter()
    now = {"wall": 1_700_000_000.0, "mono": 0.0}

    def mono() -> float:
        now["mono"] += 3.0
        return now["mono"]

    settings = Settings(
        dmm_max_items=100,
        dmm_daily_import_limit=2,
        dmm_min_bookmark_count=1000,
        dmm_refresh_interval_days=7,
        dmm_failed_retry_days=7,
        dmm_page_delay_seconds=0.0,
    )

    # 第一天：刷新清单 -> 标记 EXIST-001 -> 按收藏降序尝试前 2 部（SONE-614 成功，IMG-001 失败冷却），MIDV-700 留给下一轮。
    res1 = run_dmm_history_sync(
        context=context,
        settings=settings,
        store=store,
        reporter=reporter,
        client_factory=lambda: client,
        sleep=lambda _s: None,
        clock=mono,
        wall_clock=lambda: now["wall"],
    )

    assert client.closed is True
    assert client.calls == [(0, 100)]
    assert context.imported == ["SONE-614"]
    assert res1["status"] == "ok"
    assert res1["catalog_total"] == 5
    assert res1["existing_marked"] == 1
    assert res1["processed"] == 2
    assert res1["imported"] == 1
    assert res1["image_failed"] == 1
    assert res1["pending"] == 1  # MIDV-700 仍在队列；LOW-001 低于阈值；IMG-001 冷却中

    # 第二天（1 天后）：复用本地清单不重新请求 DMM；跳过 EXIST-001、SONE-614 和冷却中的 IMG-001，导入 MIDV-700。
    now["wall"] += 86400.0
    client2 = _FakeDmmClient({})
    res2 = run_dmm_history_sync(
        context=context,
        settings=settings,
        store=store,
        reporter=_FakeReporter(),
        client_factory=lambda: client2,
        sleep=lambda _s: None,
        clock=mono,
        wall_clock=lambda: now["wall"],
    )

    assert client2.calls == []
    assert context.imported == ["SONE-614", "MIDV-700"]
    assert res2["imported"] == 1
    assert res2["pending"] == 0


def test_dmm_history_sync_aborts_on_consecutive_import_failures(
    tmp_path: Path,
) -> None:
    store = DmmHistoryStore(tmp_path / "dmm_history.sqlite3")
    items = tuple(
        DmmHistoryItem(f"abc0000{i}", f"ABC-00{i}", 10000 - i, 10, 4.0, i)
        for i in range(1, 6)
    )
    client = _FakeDmmClient(
        {0: DmmHistoryPage(items=items, raw_count=5, unparsed_count=0)}
    )
    context = _FakeContext(
        failing_imports={
            f"ABC-00{i}": RuntimeError("upstream down") for i in range(1, 6)
        }
    )
    reporter = _FakeReporter()

    result = run_dmm_history_sync(
        context=context,
        settings=Settings(
            dmm_max_items=50,
            dmm_daily_import_limit=10,
            dmm_page_delay_seconds=0.0,
        ),
        store=store,
        reporter=reporter,
        client_factory=lambda: client,
        sleep=lambda _s: None,
        max_consecutive_failures=2,
    )

    assert result["aborted_reason"] == "consecutive_failures"
    assert result["processed"] == 2
    assert result["import_failed"] == 2
    assert result["pending"] == 3
    assert "连续失败提前结束" in reporter.events[-1]["text"]


def test_dmm_history_sync_skips_when_disabled(tmp_path: Path) -> None:
    store = DmmHistoryStore(tmp_path / "dmm_history.sqlite3")
    result = run_dmm_history_sync(
        context=_FakeContext(),
        settings=Settings(dmm_history_enabled=False),
        store=store,
        reporter=_FakeReporter(),
    )

    assert result == {"status": "skipped", "reason": "disabled"}


def test_dmm_history_sync_raises_when_initial_refresh_fails_on_empty_store(
    tmp_path: Path,
) -> None:
    store = DmmHistoryStore(tmp_path / "dmm_history.sqlite3")
    client = _FakeDmmClient({0: DmmHistoryError("HTTP 503", status_code=503)})

    with pytest.raises(DmmHistoryError, match="HTTP 503"):
        run_dmm_history_sync(
            context=_FakeContext(),
            settings=Settings(dmm_max_items=50, dmm_page_delay_seconds=0.0),
            store=store,
            reporter=_FakeReporter(),
            client_factory=lambda: client,
            sleep=lambda _s: None,
        )
