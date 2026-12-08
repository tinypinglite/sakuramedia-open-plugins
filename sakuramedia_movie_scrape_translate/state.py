"""一部影片一条记录：抓取结果、译文缓存和失败次数。"""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

MAX_ATTEMPTS = 5
_SCAN_COLUMNS = (
    "movie_number",
    "fetch_status",
    "raw_title",
    "raw_desc",
    "title_zh",
    "desc_zh",
    "fetch_attempts",
    "title_attempts",
    "desc_attempts",
)
_SCAN_COLUMNS_SQL = ", ".join(_SCAN_COLUMNS)


class DmmState:
    def __init__(self, database_path: Path):
        self.database_path = database_path
        database_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS movie_cache (
                    movie_number TEXT PRIMARY KEY,
                    fetch_status TEXT NOT NULL DEFAULT 'pending',
                    raw_title TEXT NOT NULL DEFAULT '',
                    raw_desc TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    source_id TEXT NOT NULL DEFAULT '',
                    fetch_attempts INTEGER NOT NULL DEFAULT 0,
                    fetch_error TEXT NOT NULL DEFAULT '',
                    title_zh TEXT,
                    desc_zh TEXT,
                    title_attempts INTEGER NOT NULL DEFAULT 0,
                    desc_attempts INTEGER NOT NULL DEFAULT 0,
                    title_error TEXT NOT NULL DEFAULT '',
                    desc_error TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.database_path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def load(self, movie_number: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM movie_cache WHERE movie_number = ?", (movie_number,)
            ).fetchone()
            return dict(row) if row is not None else None

    def load_many(self, movie_numbers: list[str], db=None) -> dict[str, dict]:
        if db is None:
            with self.connect() as db:
                return self.load_many(movie_numbers, db=db)
        cached = {}
        for offset in range(0, len(movie_numbers), 500):
            numbers = movie_numbers[offset:offset + 500]
            rows = db.execute(
                f"SELECT {_SCAN_COLUMNS_SQL} FROM movie_cache WHERE movie_number IN ("
                + ",".join("?" for _ in numbers) + ")",
                numbers,
            )
            cached.update((row["movie_number"], dict(row)) for row in rows)
        return cached

    def save(self, movie_number: str, **fields):
        # 列名全部由本插件代码传入；外部输入只作为参数化的列值。
        with self.connect() as db:
            db.execute(
                f"INSERT INTO movie_cache (movie_number, {', '.join(fields)}) "
                f"VALUES ({', '.join('?' for _ in range(len(fields) + 1))}) "
                "ON CONFLICT(movie_number) DO UPDATE SET "
                + ", ".join(f"{name} = excluded.{name}" for name in fields)
                + ", updated_at = CURRENT_TIMESTAMP",
                (movie_number, *fields.values()),
            )

    def record_fetch_result(self, movie_number, result):
        previous = self.load(movie_number)
        fields = dict(
            fetch_status=result.status,
            raw_title=result.title,
            raw_desc=result.desc,
            source_url=result.source_url,
            source_id=result.source_id,
            fetch_attempts=0,
            fetch_error="",
        )
        for field, source in (("title", result.title), ("desc", result.desc)):
            if previous is None or source != previous[f"raw_{field}"]:
                fields.update(
                    {
                        f"{field}_zh": None if source else "",
                        f"{field}_attempts": 0,
                        f"{field}_error": "",
                    }
                )
        self.save(movie_number, **fields)


class PipelineQueue:
    """一次运行内的临时优先级队列，避免把全部待办留在内存。"""

    def __init__(self, path: Path):
        path.unlink(missing_ok=True)
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            CREATE TABLE pipeline_queue (
                id INTEGER PRIMARY KEY,
                stage TEXT NOT NULL,
                tier INTEGER NOT NULL,
                year INTEGER NOT NULL,
                heat INTEGER NOT NULL,
                movie_id INTEGER NOT NULL,
                seq INTEGER NOT NULL,
                movie_number TEXT NOT NULL,
                title TEXT,
                summary TEXT,
                title_owner TEXT,
                summary_owner TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                field TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                value TEXT NOT NULL DEFAULT ''
            );
        """)
        self.seq = 0
        self._indexed = False

    def enqueue(self, stage, movie, *, attempts=0, field="", source="", value=""):
        self.seq += 1
        tier, year, heat = movie.priority
        self.db.execute(
            "INSERT INTO pipeline_queue (stage, tier, year, heat, movie_id, seq, "
            "movie_number, title, summary, title_owner, summary_owner, attempts, "
            "field, source, value) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                stage, tier, year, heat, movie.movie_id, self.seq,
                movie.movie_number, movie.values["title"], movie.values["summary"],
                movie.owners.get("title"), movie.owners.get("summary"),
                attempts, field, source, value,
            ),
        )

    def _ensure_index(self):
        if self._indexed:
            return
        # 阶段 1 全量写入后再建索引，避免逐条维护 6 列复合 B-tree。
        self.db.execute(
            "CREATE INDEX pipeline_queue_order ON pipeline_queue "
            "(stage, tier, year DESC, heat DESC, movie_id, seq)"
        )
        self._indexed = True

    def take(self, stage, limit=500):
        self._ensure_index()
        with self.db:
            rows = self.db.execute(
                "SELECT * FROM pipeline_queue WHERE stage = ? "
                "ORDER BY tier, year DESC, heat DESC, movie_id, seq LIMIT ?",
                (stage, limit),
            ).fetchall()
            if rows:
                self.db.execute(
                    "DELETE FROM pipeline_queue WHERE id IN ("
                    + ",".join("?" for _ in rows) + ")",
                    [row["id"] for row in rows],
                )
        return [dict(row) for row in rows]

    def close(self):
        self.db.close()
        self.path.unlink(missing_ok=True)
