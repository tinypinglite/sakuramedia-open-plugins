from __future__ import annotations

from typing import Any

import pytest

from sakuramedia_new_more_movies.client import (
    PAGE_SIZE,
    CensoredListPage,
    CensoredMovieCard,
    JavdbWebListError,
)
from sakuramedia_new_more_movies.settings import Settings
from sakuramedia_new_more_movies.sync_job import run_more_movies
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
        return {"movie_number": movie_number}


class _FakeClient:
    def __init__(self, pages: dict[int, CensoredListPage | Exception]) -> None:
        self._pages = pages
        self.requested_pages: list[int] = []
        self.closed = False

    def fetch_page(self, page: int) -> CensoredListPage:
        self.requested_pages.append(page)
        result = self._pages.get(page, CensoredListPage(items=(), raw_count=0))
        if isinstance(result, Exception):
            raise result
        return result

    def close(self) -> None:
        self.closed = True


def _full_page_with_tail(
    leading: list[CensoredMovieCard],
    *,
    prefix: str,
) -> CensoredListPage:
    filler = [
        CensoredMovieCard(f"{prefix}-{i:03d}", 0, 0.0, "2026-12-01")
        for i in range(PAGE_SIZE - len(leading))
    ]
    items = tuple(leading + filler)
    return CensoredListPage(items=items, raw_count=len(items))


def test_run_more_movies_filters_dedupes_imports_and_reports_progress() -> None:
    page1 = _full_page_with_tail(
        [
            CensoredMovieCard("EXIST-001", 20, 4.5, "2026-12-20"),
            CensoredMovieCard("LOW-001", 4, 4.2, "2026-12-19"),
            CensoredMovieCard("HOT-001", 5, 4.3, "2026-12-18"),
            CensoredMovieCard("HOT-002", 12, 4.6, "2026-12-17"),
            CensoredMovieCard("IMG-ERR", 8, 4.0, "2026-12-16"),
            CensoredMovieCard("IMP-ERR", 9, 4.1, "2026-12-15"),
        ],
        prefix="FILL",
    )
    page2 = CensoredListPage(
        items=(
            # 跨页重复的番号应跳过（大小写/下划线变体经宿主归一化同键）。
            CensoredMovieCard("hot_001", 15, 4.4, "2026-12-18"),
            CensoredMovieCard("HOT-003", 30, 4.8, "2026-12-14"),
        ),
        raw_count=2,
    )
    fake_client = _FakeClient({1: page1, 2: page2})
    context = _FakeContext(
        existing={"EXIST-001"},
        failing_imports={
            "IMG-ERR": ImageDownloadError("cover download failed"),
            "IMP-ERR": RuntimeError("metadata unavailable"),
        },
    )
    reporter = _FakeReporter()
    sleeps: list[float] = []
    now = {"t": 0.0}

    def clock() -> float:
        now["t"] += 3.0
        return now["t"]

    result = run_more_movies(
        context=context,
        settings=Settings(
            min_rating_count=5,
            max_pages=10,
            page_delay_seconds=0.5,
        ),
        reporter=reporter,
        client_factory=lambda: fake_client,
        sleep=sleeps.append,
        clock=clock,
    )

    assert fake_client.closed is True
    assert fake_client.requested_pages == [1, 2]
    assert sleeps == [0.5]
    assert context.imported == ["HOT-001", "HOT-002", "HOT-003"]
    assert result["status"] == "ok"
    assert result["pages"] == 2
    assert result["scanned"] == PAGE_SIZE + 2
    assert result["discovered"] == 5
    assert result["processed"] == 5
    assert result["imported"] == 3
    assert result["succeeded"] == 3
    assert result["skipped"] == 2
    assert result["low_rating_count"] == (PAGE_SIZE - 6) + 1
    assert result["image_failed"] == 1
    assert result["import_failed"] == 1
    assert result["page_failed"] == 0
    assert result["failed"] == 2
    assert result["pending"] == 0

    stage1 = [e for e in reporter.events if "阶段 1/2" in e["text"]]
    stage2 = [e for e in reporter.events if "阶段 2/2" in e["text"]]
    assert stage1 and stage2
    assert all(e["total"] == 0 for e in stage1)
    assert [e["current"] for e in stage1] == sorted(e["current"] for e in stage1)
    assert all(e["total"] == 5 for e in stage2)
    assert [e["current"] for e in stage2] == sorted(e["current"] for e in stage2)
    assert stage2[0]["current"] == 0
    assert stage2[-1]["current"] == 5
    assert stage2[-1]["summary_patch"]["succeeded"] == 3
    assert stage2[-1]["summary_patch"]["failed"] == 2
    assert stage2[-1]["summary_patch"]["pending"] == 0
    assert all(len(e["text"]) <= 255 for e in reporter.events)


def test_run_more_movies_raises_when_first_page_fails() -> None:
    fake_client = _FakeClient({1: JavdbWebListError("HTTP 503", status_code=503)})
    context = _FakeContext()
    reporter = _FakeReporter()

    with pytest.raises(JavdbWebListError, match="HTTP 503"):
        run_more_movies(
            context=context,
            settings=Settings(max_pages=5, page_delay_seconds=0.0),
            reporter=reporter,
            client_factory=lambda: fake_client,
            sleep=lambda _s: None,
        )
    assert fake_client.closed is True


def test_run_more_movies_keeps_discovered_when_later_page_fails() -> None:
    page1 = _full_page_with_tail(
        [CensoredMovieCard("HOT-100", 12, 4.4, "2026-12-10")],
        prefix="ZERO",
    )
    fake_client = _FakeClient(
        {
            1: page1,
            2: JavdbWebListError("HTTP 429", status_code=429),
        }
    )
    context = _FakeContext()
    reporter = _FakeReporter()

    result = run_more_movies(
        context=context,
        settings=Settings(min_rating_count=5, max_pages=5, page_delay_seconds=0.0),
        reporter=reporter,
        client_factory=lambda: fake_client,
        sleep=lambda _s: None,
    )

    assert context.imported == ["HOT-100"]
    assert result["pages"] == 1
    assert result["page_failed"] == 1
    assert result["imported"] == 1
    assert result["failed"] == 1
