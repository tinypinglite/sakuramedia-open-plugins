"""SQLite cache mapping movie numbers to JavLibrary page ids."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .movie_page import normalize_movie_number

_SCHEMA = """
CREATE TABLE IF NOT EXISTS movies (
    movie_number_key TEXT PRIMARY KEY,
    movie_number TEXT NOT NULL,
    page_id TEXT NOT NULL,
    source_url TEXT,
    updated_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class MappingEntry:
    movie_number: str
    page_id: str
    source_url: str | None


class MappingStore:
    """Small cross-process cache; only grows, stale rows are replaced."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._initialized = False

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path), timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout = 5000")
        return db

    def _ensure_schema(self) -> None:
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self._open()) as db:
                db.execute("PRAGMA journal_mode = WAL")
                db.executescript(_SCHEMA)
                db.commit()
            self._initialized = True

    def get(self, movie_number: str) -> MappingEntry | None:
        key = normalize_movie_number(movie_number)
        if not key:
            return None
        self._ensure_schema()
        with self._lock, closing(self._open()) as db:
            row = db.execute(
                """
                SELECT movie_number, page_id, source_url
                FROM movies
                WHERE movie_number_key = ?
                """,
                (key,),
            ).fetchone()
        if row is None:
            return None
        return MappingEntry(
            movie_number=str(row["movie_number"]),
            page_id=str(row["page_id"]),
            source_url=str(row["source_url"]) if row["source_url"] else None,
        )

    def upsert(
        self,
        movie_number: str,
        page_id: str,
        source_url: str | None = None,
    ) -> None:
        key = normalize_movie_number(movie_number)
        if not key or not page_id:
            return
        self._ensure_schema()
        with self._lock, closing(self._open()) as db:
            db.execute(
                """
                INSERT INTO movies
                    (movie_number_key, movie_number, page_id, source_url, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(movie_number_key) DO UPDATE SET
                    movie_number = excluded.movie_number,
                    page_id = excluded.page_id,
                    source_url = excluded.source_url,
                    updated_at = excluded.updated_at
                """,
                (key, movie_number.strip(), page_id, source_url, time.time()),
            )
            db.commit()

    def delete(self, movie_number: str) -> None:
        key = normalize_movie_number(movie_number)
        if not key:
            return
        self._ensure_schema()
        with self._lock, closing(self._open()) as db:
            db.execute(
                "DELETE FROM movies WHERE movie_number_key = ?",
                (key,),
            )
            db.commit()
