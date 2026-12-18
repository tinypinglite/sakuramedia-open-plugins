from __future__ import annotations

from typing import Any

import pytest

from sakuramedia_guangyapan_provider import library_tree as library_tree_mod
from sakuramedia_guangyapan_provider.exceptions import GuangyapanRequestError
from sakuramedia_guangyapan_provider.library_tree import (
    LIBRARY_SNAPSHOT_MAX_ATTEMPTS,
    LIBRARY_SNAPSHOT_ORDER_BY,
    LIBRARY_SNAPSHOT_SORT_TYPE,
    load_library_tree,
)

MEDIA_ROOT = "100"


class SnapshotClient:
    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = entries
        self.calls: list[tuple[str, int, int]] = []

    def list_files(
        self,
        *,
        parent_id: str = "",
        page: int = 0,
        page_size: int = 100,
        **_kwargs,
    ):
        self.calls.append((parent_id, page, page_size))
        start = page * page_size
        return self.entries[start : start + page_size], len(self.entries)


def test_flat_snapshot_request_count_is_page_based_not_directory_based() -> None:
    entries: list[dict[str, Any]] = []
    for index in range(1500):
        directory_id = f"d{index}"
        entries.append(
            {
                "fileId": directory_id,
                "fileName": directory_id,
                "resType": 2,
                "parentId": MEDIA_ROOT,
            }
        )
        entries.append(
            {
                "fileId": f"f{index}",
                "fileName": f"f{index}.mp4",
                "resType": 1,
                "fileSize": 1,
                "parentId": directory_id,
            }
        )
    client = SnapshotClient(entries)

    tree = load_library_tree(client)
    files = [
        item for item in tree.subtree_items(MEDIA_ROOT) if item.get("resType") == 1
    ]

    assert len(files) == 1500
    assert len(client.calls) == 3
    assert {call[0] for call in client.calls} == {"*"}
    assert tree.relative_path("f0", MEDIA_ROOT) == "d0/f0.mp4"


def test_flat_snapshot_rejects_missing_parent_chain() -> None:
    client = SnapshotClient(
        [
            {
                "fileId": "f1",
                "fileName": "x.mp4",
                "resType": 1,
                "fileSize": 1,
                "parentId": "missing",
            }
        ]
    )
    tree = load_library_tree(client)

    with pytest.raises(GuangyapanRequestError):
        tuple(tree.subtree(MEDIA_ROOT))


def test_flat_snapshot_rejects_short_page(monkeypatch) -> None:
    monkeypatch.setattr(library_tree_mod.time, "sleep", lambda _s: None)

    class ShortPageClient(SnapshotClient):
        def list_files(self, **kwargs):
            self.calls.append(("short", 0, 1000))
            return [], 1

    client = ShortPageClient([])
    with pytest.raises(GuangyapanRequestError):
        load_library_tree(client)
    assert len(client.calls) == LIBRARY_SNAPSHOT_MAX_ATTEMPTS


def test_flat_snapshot_uses_ctime_ascending_order() -> None:
    seen_orders: list[tuple[int, int]] = []

    class OrderClient:
        def list_files(self, *, parent_id="", page=0, page_size=1000, order_by=-1, sort_type=-1):
            seen_orders.append((order_by, sort_type))
            return (
                [
                    {
                        "fileId": "f1",
                        "fileName": "a.mp4",
                        "resType": 1,
                        "fileSize": 1,
                        "parentId": MEDIA_ROOT,
                        "fullParentIds": f"{MEDIA_ROOT}/",
                    }
                ],
                1,
            )

    load_library_tree(OrderClient())
    assert seen_orders == [(LIBRARY_SNAPSHOT_ORDER_BY, LIBRARY_SNAPSHOT_SORT_TYPE)]
    assert seen_orders == [(2, 0)]


def test_subtree_ignores_unrelated_broken_parent_chain_via_full_parent_ids() -> None:
    client = SnapshotClient(
        [
            {
                "fileId": "target-file",
                "fileName": "ok.mp4",
                "resType": 1,
                "fileSize": 10,
                "parentId": "target-dir",
                "fullParentIds": "downloads/target-dir/",
            },
            {
                "fileId": "other-file",
                "fileName": "broken.mp4",
                "resType": 1,
                "fileSize": 10,
                "parentId": "deleted-parent",
                "fullParentIds": "downloads/deleted-parent/",
            },
        ]
    )

    tree = load_library_tree(client, validate_root_ids=("target-dir",))
    items = list(tree.subtree("target-dir"))
    assert [(item["fileId"], rel) for item, rel in items] == [("target-file", "ok.mp4")]


def test_subtree_still_rejects_missing_parent_inside_target_root() -> None:
    client = SnapshotClient(
        [
            {
                "fileId": "nested-file",
                "fileName": "ok.mp4",
                "resType": 1,
                "fileSize": 10,
                "parentId": "missing-sub",
                "fullParentIds": "downloads/target-dir/missing-sub/",
            }
        ]
    )

    tree = load_library_tree(client)
    with pytest.raises(GuangyapanRequestError, match="父目录链不完整"):
        list(tree.subtree("target-dir"))


def test_load_library_tree_retries_on_duplicate_page_id(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(library_tree_mod.time, "sleep", sleeps.append)

    class FlakyDuplicateClient:
        def __init__(self) -> None:
            self.attempts = 0

        def list_files(self, *, parent_id="", page=0, page_size=1000, **_kwargs):
            if page == 0:
                self.attempts += 1
            if self.attempts == 1:
                if page == 0:
                    return ([{"fileId": f"f{i}", "fileName": f"{i}", "resType": 1, "parentId": ""} for i in range(1000)], 1001)
                return ([{"fileId": "f999", "fileName": "999", "resType": 1, "parentId": ""}], 1001)
            return ([{"fileId": "f1", "fileName": "1", "resType": 1, "parentId": ""}], 1)

    client = FlakyDuplicateClient()
    tree = load_library_tree(client)
    assert client.attempts == 2
    assert len(tree.items) == 1
    assert sleeps == [0.5]


def test_load_library_tree_retries_on_target_parent_chain_drift(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(library_tree_mod.time, "sleep", sleeps.append)

    class FlakyTreeClient:
        def __init__(self) -> None:
            self.attempts = 0

        def list_files(self, **_kwargs):
            self.attempts += 1
            if self.attempts == 1:
                return (
                    [
                        {
                            "fileId": "nested-file",
                            "fileName": "ok.mp4",
                            "resType": 1,
                            "parentId": "sub",
                            "fullParentIds": "target-dir/sub/",
                        }
                    ],
                    1,
                )
            return (
                [
                    {
                        "fileId": "sub",
                        "fileName": "sub",
                        "resType": 2,
                        "parentId": "target-dir",
                        "fullParentIds": "target-dir/",
                    },
                    {
                        "fileId": "nested-file",
                        "fileName": "ok.mp4",
                        "resType": 1,
                        "parentId": "sub",
                        "fullParentIds": "target-dir/sub/",
                    },
                ],
                2,
            )

    client = FlakyTreeClient()
    tree = load_library_tree(client, validate_root_ids=("target-dir",))
    assert client.attempts == 2
    assert [(item["fileId"], rel) for item, rel in tree.subtree("target-dir")] == [
        ("sub", "sub"),
        ("nested-file", "sub/ok.mp4"),
    ]
    assert sleeps == [0.5]


def test_load_library_tree_does_not_retry_parent_chain_cycle(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(library_tree_mod.time, "sleep", sleeps.append)

    class CycleClient:
        def __init__(self) -> None:
            self.attempts = 0

        def list_files(self, **_kwargs):
            self.attempts += 1
            return (
                [
                    {"fileId": "a", "fileName": "a", "resType": 2, "parentId": "b"},
                    {"fileId": "b", "fileName": "b", "resType": 2, "parentId": "a"},
                ],
                2,
            )

    client = CycleClient()
    with pytest.raises(GuangyapanRequestError, match="循环"):
        load_library_tree(client, validate_root_ids=("root",))
    assert client.attempts == 1
    assert sleeps == []
