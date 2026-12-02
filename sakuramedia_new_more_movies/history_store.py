"""DMM 历史热门影片本地 SQLite 清单与入库状态存储。"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from src.plugins import normalize_movie_number

from .dmm_client import DmmHistoryItem

SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS dmm_movies (
    movie_number_key TEXT PRIMARY KEY,
    movie_number TEXT NOT NULL,
    cid TEXT NOT NULL,
    bookmark_count INTEGER NOT NULL DEFAULT 0,
    review_count INTEGER NOT NULL DEFAULT 0,
    score REAL,
    rank_order INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'imported', 'failed')),
    last_error TEXT,
    last_tried_at REAL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dmm_movies_status_bookmark
ON dmm_movies (status, bookmark_count DESC, rank_order ASC);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_META_LAST_REFRESHED_AT = "last_refreshed_at"
_META_LAST_MAX_ITEMS = "last_max_items"


@dataclass(frozen=True)
class QueuedHistoryMovie:
    """待入库的历史影片记录。"""

    movie_number_key: str
    movie_number: str
    cid: str
    bookmark_count: int
    review_count: int
    score: float | None
    rank_order: int


class DmmHistoryStore:
    """持久化 DMM 历史热门清单与每部影片的入库状态，避免重复处理。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._init_lock = threading.Lock()
        self._write_lock = threading.RLock()
        self._initialized = False

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path), timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout = 5000")
        return db

    def ensure_ready(self) -> None:
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self._open()) as db:
                db.execute("PRAGMA journal_mode = WAL")
                version = int(db.execute("PRAGMA user_version").fetchone()[0])
                if version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"unsupported sqlite schema version: {version}"
                    )
                db.executescript(SCHEMA_SQL)
                if version < SCHEMA_VERSION:
                    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                db.commit()
            self._initialized = True

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.ensure_ready()
        db = self._open()
        try:
            with db:
                yield db
        finally:
            db.close()

    def get_meta(self, key: str) -> str | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT value FROM meta WHERE key = ?",
                (key,),
            ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        with self._write_lock, self.connect() as db:
            db.execute(
                """
                INSERT INTO meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def needs_refresh(
        self,
        *,
        max_items: int,
        refresh_interval_days: int,
        now: float | None = None,
    ) -> bool:
        """判断是否需要重新拉取 DMM 历史清单。"""
        if refresh_interval_days <= 0:
            return True
        if self.count_total() == 0:
            return True
        last_refreshed_raw = self.get_meta(_META_LAST_REFRESHED_AT)
        if last_refreshed_raw is None:
            return True
        try:
            last_refreshed = float(last_refreshed_raw)
        except ValueError:
            return True
        last_max_raw = self.get_meta(_META_LAST_MAX_ITEMS)
        try:
            last_max = int(last_max_raw) if last_max_raw is not None else 0
        except ValueError:
            last_max = 0
        # 用户调大了目标拉取总数时立即补拉，不必等周期过期。
        if max_items > last_max:
            return True
        current_time = time.time() if now is None else now
        return (current_time - last_refreshed) >= refresh_interval_days * 86400

    def mark_refreshed(
        self,
        *,
        max_items: int,
        now: float | None = None,
    ) -> None:
        timestamp = time.time() if now is None else now
        with self._write_lock, self.connect() as db:
            db.executemany(
                """
                INSERT INTO meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                [
                    (_META_LAST_REFRESHED_AT, str(timestamp)),
                    (_META_LAST_MAX_ITEMS, str(max_items)),
                ],
            )

    def upsert_items(
        self,
        items: Iterable[DmmHistoryItem],
        *,
        now: float | None = None,
    ) -> int:
        """写入或更新清单条目；保留已有 imported/failed 状态，不覆盖进度。"""
        timestamp = time.time() if now is None else now
        deduped: dict[str, tuple[object, ...]] = {}
        for item in items:
            number_key = normalize_movie_number(item.movie_number)
            if not number_key:
                continue
            # 同番号在 DMM 可能有普通版/限定版多个 CID，保留收藏数更高的一条。
            existing = deduped.get(number_key)
            if existing is not None and int(existing[3]) >= item.bookmark_count:
                continue
            deduped[number_key] = (
                number_key,
                item.movie_number,
                item.cid,
                item.bookmark_count,
                item.review_count,
                item.score,
                item.rank_order,
                timestamp,
            )
        if not deduped:
            return 0

        with self._write_lock, self.connect() as db:
            db.executemany(
                """
                INSERT INTO dmm_movies (
                    movie_number_key,
                    movie_number,
                    cid,
                    bookmark_count,
                    review_count,
                    score,
                    rank_order,
                    status,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                ON CONFLICT(movie_number_key) DO UPDATE SET
                    movie_number = CASE
                        WHEN excluded.bookmark_count >= dmm_movies.bookmark_count
                        THEN excluded.movie_number
                        ELSE dmm_movies.movie_number
                    END,
                    cid = CASE
                        WHEN excluded.bookmark_count >= dmm_movies.bookmark_count
                        THEN excluded.cid
                        ELSE dmm_movies.cid
                    END,
                    bookmark_count = MAX(dmm_movies.bookmark_count, excluded.bookmark_count),
                    review_count = MAX(dmm_movies.review_count, excluded.review_count),
                    score = COALESCE(excluded.score, dmm_movies.score),
                    rank_order = MIN(dmm_movies.rank_order, excluded.rank_order),
                    updated_at = excluded.updated_at
                """,
                list(deduped.values()),
            )
        return len(deduped)

    def mark_existing_imported(
        self,
        existing_keys: Iterable[str],
        *,
        now: float | None = None,
    ) -> int:
        """把宿主已存在的番号直接标为 imported，避免重复尝试入库。"""
        keys = sorted({key for key in existing_keys if key})
        if not keys:
            return 0
        timestamp = time.time() if now is None else now
        updated = 0
        # SQLite 单语句参数上限通常为 999，分批处理。
        chunk_size = 500
        with self._write_lock, self.connect() as db:
            for start in range(0, len(keys), chunk_size):
                batch = keys[start : start + chunk_size]
                placeholders = ",".join("?" for _ in batch)
                cursor = db.execute(
                    f"""
                    UPDATE dmm_movies
                    SET status = 'imported',
                        last_error = NULL,
                        updated_at = ?
                    WHERE status != 'imported'
                      AND movie_number_key IN ({placeholders})
                    """,
                    (timestamp, *batch),
                )
                updated += cursor.rowcount
        return updated

    def list_candidates(
        self,
        *,
        limit: int,
        min_bookmark_count: int = 0,
        failed_retry_days: int = 7,
        now: float | None = None,
    ) -> list[QueuedHistoryMovie]:
        """按收藏人数降序取出本轮待导入的候选影片。"""
        if limit <= 0:
            return []
        current_time = time.time() if now is None else now
        retry_before = current_time - failed_retry_days * 86400
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT
                    movie_number_key,
                    movie_number,
                    cid,
                    bookmark_count,
                    review_count,
                    score,
                    rank_order
                FROM dmm_movies
                WHERE bookmark_count >= ?
                  AND (
                      status = 'pending'
                      OR (
                          status = 'failed'
                          AND (last_tried_at IS NULL OR last_tried_at <= ?)
                      )
                  )
                ORDER BY bookmark_count DESC, rank_order ASC
                LIMIT ?
                """,
                (min_bookmark_count, retry_before, limit),
            ).fetchall()
        return [
            QueuedHistoryMovie(
                movie_number_key=str(row["movie_number_key"]),
                movie_number=str(row["movie_number"]),
                cid=str(row["cid"]),
                bookmark_count=int(row["bookmark_count"]),
                review_count=int(row["review_count"]),
                score=float(row["score"]) if row["score"] is not None else None,
                rank_order=int(row["rank_order"]),
            )
            for row in rows
        ]

    def mark_imported(
        self,
        movie_number_key: str,
        *,
        now: float | None = None,
    ) -> None:
        timestamp = time.time() if now is None else now
        with self._write_lock, self.connect() as db:
            db.execute(
                """
                UPDATE dmm_movies
                SET status = 'imported',
                    last_error = NULL,
                    last_tried_at = ?,
                    updated_at = ?
                WHERE movie_number_key = ?
                """,
                (timestamp, timestamp, movie_number_key),
            )

    def mark_failed(
        self,
        movie_number_key: str,
        error: str,
        *,
        now: float | None = None,
    ) -> None:
        timestamp = time.time() if now is None else now
        with self._write_lock, self.connect() as db:
            db.execute(
                """
                UPDATE dmm_movies
                SET status = 'failed',
                    last_error = ?,
                    last_tried_at = ?,
                    updated_at = ?
                WHERE movie_number_key = ?
                """,
                (error[:500], timestamp, timestamp, movie_number_key),
            )

    def count_total(self) -> int:
        with self.connect() as db:
            return int(db.execute("SELECT COUNT(*) FROM dmm_movies").fetchone()[0])

    def count_eligible_remaining(
        self,
        *,
        min_bookmark_count: int = 0,
        failed_retry_days: int = 7,
        now: float | None = None,
    ) -> int:
        current_time = time.time() if now is None else now
        retry_before = current_time - failed_retry_days * 86400
        with self.connect() as db:
            row = db.execute(
                """
                SELECT COUNT(*)
                FROM dmm_movies
                WHERE bookmark_count >= ?
                  AND (
                      status = 'pending'
                      OR (
                          status = 'failed'
                          AND (last_tried_at IS NULL OR last_tried_at <= ?)
                      )
                  )
                """,
                (min_bookmark_count, retry_before),
            ).fetchone()
        return int(row[0])
