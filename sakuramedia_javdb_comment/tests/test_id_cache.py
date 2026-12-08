from __future__ import annotations

import json
from pathlib import Path

from sakuramedia_javdb_comment.id_cache import JavdbIdCache

from .helpers import FakeClock


def test_id_cache_is_shared_between_instances(tmp_path: Path) -> None:
    path = tmp_path / "ids.json"
    clock = FakeClock()
    JavdbIdCache(path, clock=clock).set("ssis-001", "abc123")
    assert JavdbIdCache(path, clock=clock).get("SSIS-001") == "abc123"


def test_id_cache_never_expires_and_still_invalidates(tmp_path: Path) -> None:
    path = tmp_path / "ids.json"
    clock = FakeClock()
    cache = JavdbIdCache(path, clock=clock)
    cache.set("SSIS-001", "abc123")
    clock.advance(10 * 365 * 24 * 3600)
    assert cache.get("SSIS-001") == "abc123"
    cache.invalidate("SSIS-001")
    assert cache.get("SSIS-001") is None


def test_id_cache_accepts_entry_without_updated_at(tmp_path: Path) -> None:
    path = tmp_path / "ids.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "items": {"SSIS001": {"javdb_id": "abc123"}},
            }
        ),
        encoding="utf-8",
    )

    assert JavdbIdCache(path).get("SSIS-001") == "abc123"
