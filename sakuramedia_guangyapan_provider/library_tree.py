"""Flat library snapshots shared by scans, maintenance, and offline checks."""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from loguru import logger

from .exceptions import GuangyapanRequestError
from .guangya import MAX_LIST_PAGE_SIZE

LIBRARY_SNAPSHOT_PAGE_SIZE = MAX_LIST_PAGE_SIZE
# 实测光鸭 get_file_list：orderBy=0 为文件名、2 为 ctime、3 为 utime。
# 按 ctime 升序（sortType=0）可让新建条目追加在尾页，移动/改名也不改变位置，
# 避免并发新增插入列表中部导致分页边界重复。
LIBRARY_SNAPSHOT_ORDER_BY = 2
LIBRARY_SNAPSHOT_SORT_TYPE = 0
LIBRARY_SNAPSHOT_MAX_ATTEMPTS = 3
LIBRARY_SNAPSHOT_RETRY_DELAYS = (0.5, 1.0)


class _SnapshotDriftError(GuangyapanRequestError):
    """分页扫描期间受并发增删影响导致的瞬态快照不一致。"""


def _entry_id(item: dict[str, Any]) -> str:
    value = item.get("fileId")
    if not isinstance(value, str) or not value:
        raise GuangyapanRequestError("光鸭全库列表缺少文件 ID")
    return value


def _parent_id(item: dict[str, Any]) -> str:
    parent = item.get("parentId")
    if isinstance(parent, str):
        return parent
    full_parent_ids = item.get("fullParentIds")
    if isinstance(full_parent_ids, str):
        parts = [part for part in full_parent_ids.split("/") if part]
        return parts[-1] if parts else ""
    return ""


def _ancestor_ids(item: dict[str, Any]) -> tuple[str, ...] | None:
    """返回服务端提供的 fullParentIds 祖先链；根下条目返回空元组，非根但缺失时返回 None。"""
    raw = item.get("fullParentIds")
    parent_id = item.get("parentId")
    has_parent = isinstance(parent_id, str) and bool(parent_id)
    if not isinstance(raw, str):
        # 光鸭 protobuf JSON 会省略顶层条目的空 parentId / fullParentIds，视为根目录条目。
        return None if has_parent else ()
    parts = tuple(part for part in raw.split("/") if part)
    if not parts and has_parent:
        return None
    return parts


class LibraryTree:
    """A complete, validated snapshot of one account's normal file tree."""

    def __init__(self, items: tuple[dict[str, Any], ...]) -> None:
        self.items = items
        self._by_id: dict[str, dict[str, Any]] = {}
        self._parent: dict[str, str] = {}
        self._ancestors: dict[str, tuple[str, ...] | None] = {}
        self._children: dict[str, list[str]] = defaultdict(list)
        for item in items:
            file_id = _entry_id(item)
            if file_id in self._by_id:
                raise _SnapshotDriftError("光鸭全库列表包含重复文件 ID")
            self._by_id[file_id] = item
            parent_id = _parent_id(item)
            self._parent[file_id] = parent_id
            self._ancestors[file_id] = _ancestor_ids(item)
            if parent_id:
                self._children[parent_id].append(file_id)
        self._relative_paths: dict[tuple[str, str], str | None] = {}

    def relative_path(self, file_id: str, root_id: str) -> str | None:
        """Return the path below root_id, or None when file_id is not in that subtree."""
        key = (file_id, root_id)
        if key in self._relative_paths:
            return self._relative_paths[key]

        chain: list[str] = []
        current = file_id
        visiting: set[str] = set()
        while current:
            if current in visiting:
                raise GuangyapanRequestError("光鸭全库父目录链存在循环")
            visiting.add(current)
            item = self._by_id.get(current)
            if item is None:
                raise _SnapshotDriftError("光鸭全库父目录链不完整")
            if current == root_id:
                self._relative_paths[key] = None
                return None
            chain.append(str(item.get("fileName") or ""))
            parent = self._parent.get(current, "")
            if not parent:
                result = "/".join(reversed(chain)) if root_id == "" else None
                self._relative_paths[key] = result
                return result
            if parent == root_id:
                result = "/".join(reversed(chain))
                self._relative_paths[key] = result
                return result
            current = parent

        result = "/".join(reversed(chain)) if root_id == "" else None
        self._relative_paths[key] = result
        return result

    def subtree(
        self, root_id: str, *, strict: bool = True
    ) -> Iterator[tuple[dict[str, Any], str]]:
        """Yield all descendants of root_id together with their relative paths."""
        for item in self.items:
            file_id = _entry_id(item)
            if file_id == root_id:
                continue
            if root_id:
                ancestors = self._ancestors.get(file_id)
                if ancestors is not None and root_id not in ancestors:
                    # 借助服务端下发的祖先链直接跳过无关目录，避免其他目录被并发删除时拖垮当前扫描。
                    continue
            try:
                relative = self.relative_path(file_id, root_id)
            except GuangyapanRequestError:
                if strict:
                    raise
                # 外部扫描模式跳过账号其他无关目录的异常父链，避免中断当前目标扫描根。
                continue
            if relative is not None:
                yield item, relative

    def descendant_files(self, root_id: str) -> tuple[dict[str, Any], ...]:
        """仅基于 fullParentIds 返回 root_id 子树内的文件，供 res_type=1 快照使用。"""
        result: list[dict[str, Any]] = []
        for item in self.items:
            if item.get("resType") == 2:
                continue
            if not root_id:
                result.append(item)
                continue
            ancestors = self._ancestors.get(_entry_id(item))
            if ancestors is None:
                raise _SnapshotDriftError("光鸭文件列表缺少 fullParentIds")
            if root_id in ancestors:
                result.append(item)
        return tuple(result)

    def subtree_items(self, root_id: str) -> tuple[dict[str, Any], ...]:
        return tuple(item for item, _relative in self.subtree(root_id))

    def empty_directory_ids(self, root_id: str) -> set[str]:
        """Return the highest empty directories below root_id, excluding root_id."""
        candidates, _skipped = self.empty_directory_summary(root_id)
        return candidates

    def empty_directory_summary(self, root_id: str) -> tuple[set[str], int]:
        """Return topmost empty directories and the nested empties they subsume."""
        subtree = self.subtree_items(root_id)
        directory_ids = {root_id}
        depths = {root_id: 0}
        has_file: dict[str, bool] = defaultdict(bool)
        children: dict[str, list[str]] = defaultdict(list)
        for item in subtree:
            file_id = _entry_id(item)
            if item.get("resType") == 2:
                directory_ids.add(file_id)
                children[self._parent.get(file_id, "")].append(file_id)
                depths[file_id] = len(
                    (self.relative_path(file_id, root_id) or "").split("/")
                )
            else:
                has_file[self._parent.get(file_id, "")] = True

        empty: dict[str, bool] = {}
        for directory_id in sorted(
            directory_ids, key=lambda value: depths.get(value, 0), reverse=True
        ):
            subtree_empty = not has_file.get(directory_id, False)
            for child_id in children.get(directory_id, []):
                if not empty.get(child_id, False):
                    subtree_empty = False
                    break
            empty[directory_id] = subtree_empty

        candidates: set[str] = set()
        all_empty: set[str] = set()
        for directory_id in directory_ids:
            if directory_id == root_id or not empty.get(directory_id, False):
                continue
            all_empty.add(directory_id)
            parent_id = self._parent.get(directory_id, "")
            if parent_id == root_id or (
                parent_id in directory_ids and not empty.get(parent_id, False)
            ):
                candidates.add(directory_id)
        return candidates, len(all_empty - candidates)

    def directory_count(self, root_id: str) -> int:
        return (
            sum(
                1
                for item, _relative in self.subtree(root_id)
                if item.get("resType") == 2
            )
            + 1
        )


def _load_library_tree_once(
    client: Any,
    *,
    progress_callback: Callable[[int, int], None] | None = None,
    res_type: int | None = None,
) -> LibraryTree:
    items: list[dict[str, Any]] = []
    page = 0
    consumed = 0
    seen: set[str] = set()
    while True:
        list_kwargs: dict[str, Any] = {
            "parent_id": "*",
            "page": page,
            "page_size": LIBRARY_SNAPSHOT_PAGE_SIZE,
            "order_by": LIBRARY_SNAPSHOT_ORDER_BY,
            "sort_type": LIBRARY_SNAPSHOT_SORT_TYPE,
        }
        if res_type is not None:
            list_kwargs["res_type"] = res_type
        batch, total = client.list_files(**list_kwargs)
        if not isinstance(batch, list) or any(
            not isinstance(item, dict) for item in batch
        ):
            raise GuangyapanRequestError("光鸭全库列表分页结果无效")
        for item in batch:
            file_id = _entry_id(item)
            if file_id in seen:
                raise _SnapshotDriftError("光鸭全库列表分页结果重复")
            seen.add(file_id)
            items.append(item)
        consumed += len(batch)
        target_total = int(total or 0)
        if progress_callback is not None:
            progress_callback(consumed, target_total)
        if not batch:
            if consumed < target_total:
                raise _SnapshotDriftError("光鸭全库列表分页不完整")
            break
        if consumed >= target_total:
            break
        if len(batch) < LIBRARY_SNAPSHOT_PAGE_SIZE:
            if page == 0 and target_total > LIBRARY_SNAPSHOT_PAGE_SIZE:
                # 首页即返回少于请求上限且总数更大，说明服务端再次压低了 pageSize 上限，不做漂移重试。
                raise GuangyapanRequestError("光鸭全库列表单页返回数量低于请求上限")
            # 尾页或小库受并发删减影响导致 total 略大于实得条数，按瞬态漂移走重试。
            raise _SnapshotDriftError("光鸭全库列表分页不完整")
        page += 1
    return LibraryTree(tuple(items))


def load_library_tree(
    client: Any,
    *,
    progress_callback: Callable[[int, int], None] | None = None,
    validate_root_ids: Sequence[str] = (),
    res_type: int | None = None,
) -> LibraryTree:
    """Load a stable, fully paginated snapshot through parentId="*", retrying on drift."""
    roots = tuple(dict.fromkeys(validate_root_ids))
    for attempt in range(1, LIBRARY_SNAPSHOT_MAX_ATTEMPTS + 1):
        try:
            tree = _load_library_tree_once(
                client,
                progress_callback=progress_callback,
                res_type=res_type,
            )
            for root_id in roots:
                if res_type == 1:
                    tree.descendant_files(root_id)
                else:
                    for _item, _relative in tree.subtree(root_id):
                        pass
            return tree
        except _SnapshotDriftError as exc:
            if attempt >= LIBRARY_SNAPSHOT_MAX_ATTEMPTS:
                raise
            delay = LIBRARY_SNAPSHOT_RETRY_DELAYS[
                min(attempt - 1, len(LIBRARY_SNAPSHOT_RETRY_DELAYS) - 1)
            ]
            logger.warning(
                "光鸭全库快照遇到并发波动，准备重试 attempt={}/{} delay={}s reason={}",
                attempt,
                LIBRARY_SNAPSHOT_MAX_ATTEMPTS,
                delay,
                exc,
            )
            time.sleep(delay)
    raise AssertionError("unreachable")


__all__ = [
    "LIBRARY_SNAPSHOT_MAX_ATTEMPTS",
    "LIBRARY_SNAPSHOT_ORDER_BY",
    "LIBRARY_SNAPSHOT_PAGE_SIZE",
    "LIBRARY_SNAPSHOT_RETRY_DELAYS",
    "LIBRARY_SNAPSHOT_SORT_TYPE",
    "LibraryTree",
    "load_library_tree",
]
