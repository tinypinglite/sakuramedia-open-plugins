"""基于本地 R18.dev 精简 SQLite 的订阅演员影片列表同步与派生索引。

上游每周发布的 ``r18dev.sqlite3`` 为只读主库，仅含影片正向表且 2026-02 起新片无
``dvd_id``。本模块在本地按需构建派生的 ``r18dev-actor-index.sqlite3``（演员名
归一化索引、去噪后的女优作品列表，以及无 ``dvd_id`` 正片的番号反查表），并在
``actor-sync-state.json`` 中持久化每位订阅演员的首次全量与增量水位状态。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

import portalocker
from loguru import logger
from src.plugins import (
    PluginActorMoviePage,
    PluginActorMovieQuery,
    PluginActorRef,
)

from .dataset import dataset_db_path

try:
    from opencc import OpenCC

    _SCRIPT_CONVERTERS: tuple[Any, ...] = (
        OpenCC("t2s"),
        OpenCC("s2t"),
        OpenCC("t2jp"),
        OpenCC("jp2t"),
    )
except Exception:  # pragma: no cover - opencc 在运行环境缺失时降级为原串匹配
    _SCRIPT_CONVERTERS = ()

ACTOR_INDEX_FILENAME = "r18dev-actor-index.sqlite3"
ACTOR_STATE_FILENAME = "actor-sync-state.json"
INDEX_SCHEMA_VERSION = 1
STATE_VERSION = 1
PAGE_SIZE = 200
INCREMENTAL_LOOKBACK_DAYS = 30
_LOCK_TIMEOUT_SECONDS = 90.0
_BATCH_SIZE = 50000

_VARIANT_TITLE_MARKERS = (
    "【FANZA限定】",
    "【数量限定】",
    "【プレコレ】",
    "【ベストヒッツ】",
    "【アウトレット】",
    "【特選アウトレット】",
    "【AIリマスター",
    "【DOD専用】",
    "【プレイバック】",
    "【復刻版】",
    "（ブルーレイディスク）",
    "（BOD）",
    "（DOD）",
)
# FANZA 实体/重发衍生渠道前缀：9=蓝光、7=ベストヒッツ、77/88=プレコレ、4=廉价/4K 再版。
_VARIANT_CHANNELS = frozenset({"4", "7", "9", "77", "88"})
_VARIANT_ALPHA_PREFIX_RE = re.compile(
    r"^(?:k\d|k[a-z]\d|4k|ftkt|ztkt|tkt)",
    re.IGNORECASE,
)
# 特例系列（数字属于番号本体）：3DSVR / T28 / T38 / TMA 年度 ID 系列。
_SPECIAL_CID_RE = re.compile(
    r"^(?:(?:[a-z]+_)?\d+)?"
    r"(?P<prefix>3dsvr|t[23]8|(?:14|2[3-9]|3[0-9])id)"
    r"0*(?P<num>\d{1,5})(?P<tail>[a-z0-9]*)$",
    re.IGNORECASE,
)
_GENERIC_CID_RE = re.compile(
    r"^(?P<chan>(?:[a-z]+_)?\d+)?"
    r"(?P<alpha>[a-z]{2,10})0*(?P<num>\d{1,5})(?P<tail>[a-z0-9]*)$",
    re.IGNORECASE,
)
# 与宿主 classify_movie_number 的 standard 规则保持一致，确保吐出的番号能被宿主正确路由。
_STANDARD_DVD_RE = re.compile(
    r"^(?P<prefix>3DSVR|T[23]8|(?:14|2[3-9]|30)ID|(?:\d{2,3})?[A-Z]{2,10})"
    r"-0*(?P<num>\d{1,6})(?P<suffix>[A-Z]?)$"
)
_KEY_STRIP_RE = re.compile(
    r"[\s\u3000·・\-—_.,，、;；:：/／|｜()（）\[\]【】「」『』\"'“”‘’]+"
)
_ALIAS_SPLIT_RE = re.compile(r"[,，、;；/／|｜]+")
_PAREN_RE = re.compile(r"[（(]([^）)]*)[）)]?")
_AGE_PAREN_RE = re.compile(r"[（(]\d+[）)]\s*$")
_ASCII_WORD_RE = re.compile(r"^[A-Za-z]{2,}$")


class Translator(Protocol):
    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class ActorIndexError(RuntimeError):
    """本地主数据集损坏或派生索引读取失败。"""


@contextmanager
def _exclusive_file_lock(
    path: Path, *, timeout_seconds: float = _LOCK_TIMEOUT_SECONDS
) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with portalocker.Lock(
        str(path),
        mode="a+",
        timeout=timeout_seconds,
        flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
    ):
        yield


def _parse_iso_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if len(cleaned) < 10:
        return None
    try:
        return date.fromisoformat(cleaned[:10])
    except ValueError:
        return None


def _max_iso_date(*values: str | date | None) -> str | None:
    dates = [parsed for value in values if (parsed := _parse_iso_date(value))]
    return max(dates).isoformat() if dates else None


def normalize_name_key(value: str | None) -> str:
    """演员名检索键：NFKC + casefold + 去除空白与常见标点。"""
    if not isinstance(value, str):
        return ""
    normalized = unicodedata.normalize("NFKC", value).strip().casefold()
    return _KEY_STRIP_RE.sub("", normalized)


def split_actress_variants(raw: str | None) -> tuple[str, ...]:
    """拆分 ``河北彩伽（河北彩花）`` 类括号别名；保留 ``Mei(22)`` 素人年龄原形不拆。"""
    text = (raw or "").strip()
    if not text:
        return ()
    if _AGE_PAREN_RE.search(text):
        return (text,)
    names: list[str] = [text]
    if "(" in text or "（" in text:
        base = _PAREN_RE.sub("", text).strip()
        if base:
            names.append(base)
        for group in _PAREN_RE.findall(text):
            cleaned = group.strip()
            if not cleaned or cleaned.isdigit() or cleaned == "仮":
                continue
            for part in _ALIAS_SPLIT_RE.split(cleaned):
                piece = part.strip()
                if piece and not piece.isdigit() and piece != "仮":
                    names.append(piece)
    return tuple(dict.fromkeys(names))


def expand_name_keys(raw: str | None) -> set[str]:
    """展开一个演员名对应的全部检索键（含括号别名与繁简/日文新旧字体变体）。"""
    keys: set[str] = set()
    for name in split_actress_variants(raw):
        base_key = normalize_name_key(name)
        if base_key:
            keys.add(base_key)
        if not name.isascii():
            for converter in _SCRIPT_CONVERTERS:
                try:
                    converted = converter.convert(name)
                except Exception:
                    continue
                variant_key = normalize_name_key(converted)
                if variant_key:
                    keys.add(variant_key)
    return keys


def reversed_romaji_keys(raw: str | None) -> set[str]:
    """为两词纯拉丁罗马音生成名序互换键（如 ``Aoi Tsukasa`` -> ``tsukasaaoi``）。"""
    keys: set[str] = set()
    for name in split_actress_variants(raw):
        if not name.isascii():
            continue
        parts = [part for part in re.split(r"[\s·\-_]+", name.strip()) if part]
        if len(parts) == 2 and all(_ASCII_WORD_RE.fullmatch(part) for part in parts):
            swapped = normalize_name_key(f"{parts[1]} {parts[0]}")
            if swapped:
                keys.add(swapped)
    return keys


def extract_standard_movie_number(
    content_id: str,
    dvd_id: str | None,
    title_ja: str | None,
) -> tuple[str, str] | None:
    """提取标准正片番号与归一化去重键 ``(movie_number, dvd_key)``，跳过衍生 SKU。"""
    if title_ja and any(marker in title_ja for marker in _VARIANT_TITLE_MARKERS):
        return None

    if dvd_id:
        cleaned = dvd_id.strip().upper().replace("_", "-")
        if cleaned.startswith(("77", "88")):
            return None
        matched = _STANDARD_DVD_RE.fullmatch(cleaned)
        if matched is None:
            return None
        prefix = matched.group("prefix")
        num_int = int(matched.group("num"))
        if num_int <= 0:
            return None
        suffix = matched.group("suffix")
        return cleaned, f"{prefix}-{num_int}{suffix}"

    low = (content_id or "").strip().lower()
    if not low:
        return None

    special = _SPECIAL_CID_RE.fullmatch(low)
    if special is not None:
        tail = special.group("tail")
        if tail and tail != "z":
            return None
        prefix = special.group("prefix").upper()
        num_int = int(special.group("num"))
        if num_int <= 0:
            return None
        suffix = tail.upper() if tail == "z" else ""
        num_str = f"{num_int:03d}" if num_int < 1000 else str(num_int)
        display = f"{prefix}-{num_str}{suffix}"
        if _STANDARD_DVD_RE.fullmatch(display) is None:
            return None
        return display, f"{prefix}-{num_int}{suffix}"

    generic = _GENERIC_CID_RE.fullmatch(low)
    if generic is None:
        return None
    chan = generic.group("chan") or ""
    alpha = generic.group("alpha")
    tail = generic.group("tail")
    if (
        chan in _VARIANT_CHANNELS
        or (tail and tail != "z")
        or _VARIANT_ALPHA_PREFIX_RE.match(alpha)
    ):
        return None
    num_int = int(generic.group("num"))
    if num_int <= 0:
        return None
    prefix = alpha.upper()
    suffix = tail.upper() if tail == "z" else ""
    num_str = f"{num_int:03d}" if num_int < 1000 else str(num_int)
    display = f"{prefix}-{num_str}{suffix}"
    if _STANDARD_DVD_RE.fullmatch(display) is None:
        return None
    return display, f"{prefix}-{num_int}{suffix}"


def _video_priority(jacket_path: str | None) -> int:
    path = jacket_path or ""
    if path.startswith("digital/video/"):
        return 0
    if path.startswith("mono/movie/"):
        return 1
    return 2


def actor_index_path(data_dir: Path) -> Path:
    return Path(data_dir) / ACTOR_INDEX_FILENAME


def actor_state_path(data_dir: Path) -> Path:
    return Path(data_dir) / ACTOR_STATE_FILENAME


def actor_fingerprint(actor: PluginActorRef) -> str:
    aliases = sorted(
        {
            name.strip().casefold()
            for name in actor.alias_names
            if name and name.strip()
        }
    )
    payload = {
        "name": actor.name.strip().casefold(),
        "aliases": aliases,
        "gender": actor.gender,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class R18DevActorIndex:
    """基于只读主数据集按需构建的本地演员作品与派生番号索引。"""

    def __init__(self, *, data_dir: Path, i18n: Translator) -> None:
        self.data_dir = Path(data_dir)
        self.i18n = i18n
        self._thread_lock = threading.Lock()
        self._lock_path = self.data_dir / f".{ACTOR_INDEX_FILENAME}.lock"
        self._logged_missing_db = False

    def _corrupted_error(self) -> ActorIndexError:
        return ActorIndexError(
            self.i18n.t(
                "errors.dataset_corrupted",
                default="Local R18.dev dataset file is corrupted or unreadable",
            )
        )

    def _dataset_signature(self, db_path: Path) -> str:
        stat = db_path.stat()
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            meta = dict(conn.execute("SELECT key, value FROM _meta").fetchall())
        except sqlite3.Error as exc:
            raise self._corrupted_error() from exc
        finally:
            conn.close()
        parts = (
            f"v{INDEX_SCHEMA_VERSION}",
            str(meta.get("schema_version") or ""),
            str(meta.get("dump_date") or ""),
            str(meta.get("built_at") or ""),
            str(meta.get("video_count") or ""),
            str(stat.st_size),
            str(stat.st_mtime_ns),
        )
        return "|".join(parts)

    def _is_index_current(self, idx_path: Path, signature: str) -> bool:
        if not idx_path.is_file():
            return False
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                f"file:{idx_path}?mode=ro", uri=True, timeout=5.0
            )
            row = conn.execute(
                "SELECT value FROM _meta WHERE key = 'source_signature'"
            ).fetchone()
            return row is not None and str(row[0]) == signature
        except sqlite3.Error:
            return False
        finally:
            if conn is not None:
                conn.close()

    def ensure_current(self) -> Path | None:
        """确保派生索引与当前 ``r18dev.sqlite3`` 同步；主库尚未下载时返回 None。"""
        db_path = dataset_db_path(self.data_dir)
        if not db_path.is_file():
            if not self._logged_missing_db:
                logger.info(
                    "R18.dev 本地数据集尚未同步，跳过演员索引构建 path={}",
                    db_path,
                )
                self._logged_missing_db = True
            return None
        self._logged_missing_db = False

        signature = self._dataset_signature(db_path)
        idx_path = actor_index_path(self.data_dir)
        if self._is_index_current(idx_path, signature):
            return idx_path

        with self._thread_lock:
            with _exclusive_file_lock(self._lock_path):
                signature = self._dataset_signature(db_path)
                if self._is_index_current(idx_path, signature):
                    return idx_path
                self._rebuild(db_path=db_path, idx_path=idx_path, signature=signature)
                return idx_path

    def _rebuild(
        self, *, db_path: Path, idx_path: Path, signature: str
    ) -> None:
        started = time.perf_counter()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.data_dir / f".{ACTOR_INDEX_FILENAME}.{uuid4().hex}.tmp"
        src: sqlite3.Connection | None = None
        dst: sqlite3.Connection | None = None
        replaced = False
        try:
            src = sqlite3.connect(
                f"file:{db_path}?mode=ro", uri=True, timeout=5.0
            )
            dst = sqlite3.connect(str(tmp_path))
            dst.execute("PRAGMA journal_mode = OFF")
            dst.execute("PRAGMA synchronous = OFF")
            dst.execute("PRAGMA temp_store = MEMORY")
            dst.executescript(
                """
                CREATE TABLE _meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                ) WITHOUT ROWID;
                CREATE TABLE actress_names (
                    name_key TEXT NOT NULL,
                    actress_id INTEGER NOT NULL
                );
                CREATE TABLE actress_movies (
                    actress_id INTEGER NOT NULL,
                    dvd_key TEXT NOT NULL,
                    movie_number TEXT NOT NULL,
                    release_date TEXT NOT NULL
                );
                CREATE TABLE derived_video_keys (
                    dvd_key TEXT NOT NULL,
                    content_id TEXT NOT NULL,
                    priority INTEGER NOT NULL
                );
                """
            )

            name_batch: list[tuple[str, int]] = []
            name_total = 0
            for aid, kanji, romaji in src.execute(
                "SELECT id, name_kanji, name_romaji FROM actresses"
            ):
                actress_id = int(aid)
                for key in expand_name_keys(kanji) | expand_name_keys(romaji):
                    name_batch.append((key, actress_id))
                    name_total += 1
                    if len(name_batch) >= _BATCH_SIZE:
                        dst.executemany(
                            "INSERT INTO actress_names VALUES (?, ?)",
                            name_batch,
                        )
                        name_batch.clear()
            if name_batch:
                dst.executemany(
                    "INSERT INTO actress_names VALUES (?, ?)", name_batch
                )
                name_batch.clear()

            # 按 (actress_id, dvd_key) 去重合并，避免不同年代撞车番号跨女优串片。
            per_actress: dict[int, dict[str, tuple[str, str, int]]] = {}
            derived_batch: list[tuple[str, str, int]] = []
            derived_total = 0
            for (
                content_id,
                dvd_id,
                dvd_key_col,
                title_ja,
                release_date,
                jacket_path,
                actress_ids_raw,
            ) in src.execute(
                "SELECT content_id, dvd_id, dvd_key, title_ja, release_date, "
                "jacket_path, actress_ids FROM videos"
            ):
                if not actress_ids_raw and dvd_key_col is not None:
                    continue
                extracted = extract_standard_movie_number(
                    content_id, dvd_id, title_ja
                )
                if extracted is None:
                    continue
                movie_number, dvd_key = extracted
                priority = _video_priority(jacket_path)
                rel_text = (
                    parsed.isoformat()
                    if (parsed := _parse_iso_date(release_date)) is not None
                    else ""
                )
                if dvd_key_col is None:
                    derived_batch.append((dvd_key, content_id, priority))
                    derived_total += 1
                    if len(derived_batch) >= _BATCH_SIZE:
                        dst.executemany(
                            "INSERT INTO derived_video_keys VALUES (?, ?, ?)",
                            derived_batch,
                        )
                        derived_batch.clear()
                if not actress_ids_raw:
                    continue
                for token in actress_ids_raw.split(","):
                    cleaned_token = token.strip()
                    if not cleaned_token.isdigit():
                        continue
                    actress_id = int(cleaned_token)
                    actress_map = per_actress.setdefault(actress_id, {})
                    existing = actress_map.get(dvd_key)
                    if existing is None:
                        actress_map[dvd_key] = (movie_number, rel_text, priority)
                    else:
                        ex_num, ex_rel, ex_prio = existing
                        if priority < ex_prio or (
                            priority == ex_prio
                            and rel_text
                            and (not ex_rel or rel_text < ex_rel)
                        ):
                            actress_map[dvd_key] = (
                                movie_number,
                                rel_text or ex_rel,
                                priority,
                            )
                        elif not ex_rel and rel_text:
                            actress_map[dvd_key] = (ex_num, rel_text, ex_prio)

            if derived_batch:
                dst.executemany(
                    "INSERT INTO derived_video_keys VALUES (?, ?, ?)",
                    derived_batch,
                )
                derived_batch.clear()

            movie_batch: list[tuple[int, str, str, str]] = []
            movie_total = 0
            for actress_id, actress_map in per_actress.items():
                for dvd_key, (movie_number, rel_text, _prio) in actress_map.items():
                    movie_batch.append((actress_id, dvd_key, movie_number, rel_text))
                    movie_total += 1
                    if len(movie_batch) >= _BATCH_SIZE:
                        dst.executemany(
                            "INSERT INTO actress_movies VALUES (?, ?, ?, ?)",
                            movie_batch,
                        )
                        movie_batch.clear()
            if movie_batch:
                dst.executemany(
                    "INSERT INTO actress_movies VALUES (?, ?, ?, ?)",
                    movie_batch,
                )
                movie_batch.clear()
            per_actress.clear()

            dst.executemany(
                "INSERT INTO _meta (key, value) VALUES (?, ?)",
                [
                    ("index_schema_version", str(INDEX_SCHEMA_VERSION)),
                    ("source_signature", signature),
                ],
            )
            dst.execute(
                "CREATE INDEX idx_actress_names_key ON actress_names(name_key)"
            )
            dst.execute(
                "CREATE INDEX idx_actress_movies_order "
                "ON actress_movies(actress_id, release_date DESC, movie_number ASC)"
            )
            dst.execute(
                "CREATE INDEX idx_derived_video_keys "
                "ON derived_video_keys(dvd_key, priority)"
            )
            dst.commit()
            dst.close()
            dst = None
            src.close()
            src = None
            os.replace(tmp_path, idx_path)
            replaced = True
        except sqlite3.Error as exc:
            raise self._corrupted_error() from exc
        finally:
            if src is not None:
                src.close()
            if dst is not None:
                dst.close()
            if not replaced:
                tmp_path.unlink(missing_ok=True)
        logger.info(
            "R18.dev 演员索引构建完成 names={} actress_movies={} derived_keys={} elapsed={:.2f}s",
            name_total,
            movie_total,
            derived_total,
            time.perf_counter() - started,
        )

    def lookup_derived_content_ids(
        self, dvd_keys: Sequence[str]
    ) -> tuple[str, ...]:
        """仅在现成索引最新时按推导 ``dvd_key`` 反查 ``content_id``，不触发构建。"""
        if not dvd_keys:
            return ()
        db_path = dataset_db_path(self.data_dir)
        idx_path = actor_index_path(self.data_dir)
        if not db_path.is_file() or not idx_path.is_file():
            return ()
        try:
            signature = self._dataset_signature(db_path)
            if not self._is_index_current(idx_path, signature):
                return ()
            conn = sqlite3.connect(
                f"file:{idx_path}?mode=ro", uri=True, timeout=2.0
            )
            try:
                placeholders = ",".join("?" for _ in dvd_keys)
                rows = conn.execute(
                    f"SELECT content_id FROM derived_video_keys "
                    f"WHERE dvd_key IN ({placeholders}) "
                    f"ORDER BY priority ASC, content_id ASC",
                    tuple(dvd_keys),
                ).fetchall()
            finally:
                conn.close()
        except (ActorIndexError, sqlite3.Error, OSError):
            return ()
        return tuple(dict.fromkeys(str(row[0]) for row in rows if row[0]))

    def resolve_actress_ids(
        self,
        idx_path: Path,
        *,
        name: str,
        alias_names: Sequence[str],
    ) -> tuple[int, ...]:
        """优先精确归一化键匹配；未命中时再对两词罗马音做名序互换兜底。"""
        raw_names = [name, *alias_names]
        primary_keys: set[str] = set()
        for value in raw_names:
            primary_keys.update(expand_name_keys(value))
        if not primary_keys:
            return ()

        conn = sqlite3.connect(
            f"file:{idx_path}?mode=ro", uri=True, timeout=5.0
        )
        try:
            matched = self._query_actress_ids(conn, primary_keys)
            if matched:
                return matched
            swapped_keys: set[str] = set()
            for value in raw_names:
                swapped_keys.update(reversed_romaji_keys(value))
            swapped_keys -= primary_keys
            if not swapped_keys:
                return ()
            return self._query_actress_ids(conn, swapped_keys)
        except sqlite3.Error as exc:
            raise self._corrupted_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _query_actress_ids(
        conn: sqlite3.Connection, keys: set[str]
    ) -> tuple[int, ...]:
        ordered_keys = sorted(keys)
        placeholders = ",".join("?" for _ in ordered_keys)
        rows = conn.execute(
            f"SELECT DISTINCT actress_id FROM actress_names "
            f"WHERE name_key IN ({placeholders}) ORDER BY actress_id ASC",
            ordered_keys,
        ).fetchall()
        return tuple(int(row[0]) for row in rows)

    def query_actor_movies(
        self,
        idx_path: Path,
        *,
        actress_ids: Sequence[int],
        cutoff_date: str | None,
        offset: int,
        limit: int,
    ) -> tuple[list[tuple[str, str]], bool]:
        """按发行日期倒序返回一页 ``(movie_number, release_date)`` 及 ``has_next``。"""
        if not actress_ids:
            return [], False
        conn = sqlite3.connect(
            f"file:{idx_path}?mode=ro", uri=True, timeout=5.0
        )
        try:
            fetch_limit = limit + 1
            if len(actress_ids) == 1:
                params: list[Any] = [int(actress_ids[0])]
                where = "WHERE actress_id = ?"
                if cutoff_date is not None:
                    where += " AND release_date >= ?"
                    params.append(cutoff_date)
                params.extend((fetch_limit, offset))
                rows = conn.execute(
                    f"SELECT movie_number, release_date FROM actress_movies "
                    f"{where} "
                    f"ORDER BY release_date DESC, movie_number ASC "
                    f"LIMIT ? OFFSET ?",
                    params,
                ).fetchall()
            else:
                placeholders = ",".join("?" for _ in actress_ids)
                params = [int(aid) for aid in actress_ids]
                where = f"WHERE actress_id IN ({placeholders})"
                if cutoff_date is not None:
                    where += " AND release_date >= ?"
                    params.append(cutoff_date)
                params.extend((fetch_limit, offset))
                rows = conn.execute(
                    f"SELECT MIN(movie_number) AS movie_number, "
                    f"MAX(release_date) AS release_date "
                    f"FROM actress_movies {where} "
                    f"GROUP BY dvd_key "
                    f"ORDER BY release_date DESC, movie_number ASC "
                    f"LIMIT ? OFFSET ?",
                    params,
                ).fetchall()
        except sqlite3.Error as exc:
            raise self._corrupted_error() from exc
        finally:
            conn.close()

        has_next = len(rows) > limit
        items = [(str(row[0]), str(row[1] or "")) for row in rows[:limit]]
        return items, has_next


@dataclass(frozen=True)
class ActorSyncState:
    fingerprint: str
    resolved_actress_ids: tuple[int, ...] = ()
    full_synced_at: float | None = None
    last_synced_at: float | None = None
    latest_release_date: str | None = None
    pending_latest_release_date: str | None = None

    @classmethod
    def from_payload(cls, payload: Any) -> ActorSyncState | None:
        if not isinstance(payload, dict):
            return None
        fingerprint = payload.get("fingerprint")
        if not isinstance(fingerprint, str) or not fingerprint:
            return None
        raw_ids = payload.get("resolved_actress_ids", [])
        if not isinstance(raw_ids, list) or any(
            not isinstance(item, int) or isinstance(item, bool)
            for item in raw_ids
        ):
            return None
        return cls(
            fingerprint=fingerprint,
            resolved_actress_ids=tuple(sorted(set(raw_ids))),
            full_synced_at=_optional_float(payload.get("full_synced_at")),
            last_synced_at=_optional_float(payload.get("last_synced_at")),
            latest_release_date=_optional_iso_date(
                payload.get("latest_release_date")
            ),
            pending_latest_release_date=_optional_iso_date(
                payload.get("pending_latest_release_date")
            ),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "resolved_actress_ids": list(self.resolved_actress_ids),
            "full_synced_at": self.full_synced_at,
            "last_synced_at": self.last_synced_at,
            "latest_release_date": self.latest_release_date,
            "pending_latest_release_date": self.pending_latest_release_date,
        }


def _optional_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _optional_iso_date(value: Any) -> str | None:
    parsed = _parse_iso_date(value)
    return parsed.isoformat() if parsed is not None else None


class R18DevActorStateStore:
    """持久化订阅演员的首次全量与增量水位状态。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(".lock")
        self._thread_lock = threading.RLock()

    def get(self, actor_id: int) -> ActorSyncState | None:
        payload = self._read_json()
        actors = self._actors(payload)
        return ActorSyncState.from_payload(actors.get(str(actor_id)))

    def save(self, actor_id: int, state: ActorSyncState) -> None:
        with self._thread_lock:
            with _exclusive_file_lock(self.lock_path):
                payload = self._read_json()
                actors = self._actors(payload)
                actors[str(actor_id)] = state.to_payload()
                self._write_json_atomic(
                    {"version": STATE_VERSION, "actors": actors}
                )

    def _read_json(self) -> Any | None:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.warning(
                "R18.dev 演员同步状态文件不可读 path={} detail={}",
                self.path,
                exc,
            )
            return None

    def _write_json_atomic(self, payload: Any) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    @staticmethod
    def _actors(payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {}
        if payload.get("version") != STATE_VERSION:
            return {}
        actors = payload.get("actors")
        return dict(actors) if isinstance(actors, dict) else {}


class R18DevActorMovieSource:
    """将本地 R18.dev 演员索引转为宿主订阅演员同步的分页结果。"""

    def __init__(
        self,
        *,
        actor_index: R18DevActorIndex,
        state_store: R18DevActorStateStore,
        page_size: int = PAGE_SIZE,
        lookback_days: int = INCREMENTAL_LOOKBACK_DAYS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.actor_index = actor_index
        self.state_store = state_store
        self.page_size = page_size
        self.lookback_days = lookback_days
        self._clock = clock

    def fetch_actor_movies(
        self, query: PluginActorMovieQuery
    ) -> PluginActorMoviePage | None:
        actor = query.actor
        # R18.dev 离线数据集只包含女优表，明确男优直接跳过避免同名误伤。
        if actor.gender == 2:
            return None

        idx_path = self.actor_index.ensure_current()
        if idx_path is None:
            return None

        actress_ids = self.actor_index.resolve_actress_ids(
            idx_path,
            name=actor.name,
            alias_names=actor.alias_names,
        )
        if not actress_ids:
            return None

        fingerprint = actor_fingerprint(actor)
        state = self._load_state(actor, fingerprint, actress_ids)
        offset = self._parse_cursor(query.cursor)
        start = query.cursor is None
        if start:
            state = replace(
                state,
                resolved_actress_ids=actress_ids,
                pending_latest_release_date=None,
                full_synced_at=(
                    None if query.mode == "full" else state.full_synced_at
                ),
            )
            self.state_store.save(actor.actor_id, state)

        full = query.mode == "full" or state.full_synced_at is None
        cutoff_date = (
            None
            if full
            else self._incremental_cutoff(state.latest_release_date)
        )

        items, has_next = self.actor_index.query_actor_movies(
            idx_path,
            actress_ids=actress_ids,
            cutoff_date=cutoff_date,
            offset=offset,
            limit=self.page_size,
        )

        page_dates = [rel for _, rel in items if rel]
        latest_on_page = max(page_dates) if page_dates else None
        state = replace(
            state,
            pending_latest_release_date=_max_iso_date(
                state.pending_latest_release_date,
                latest_on_page,
            ),
        )
        next_cursor = str(offset + self.page_size) if has_next else None
        if next_cursor is None:
            now = self._clock()
            state = replace(
                state,
                resolved_actress_ids=actress_ids,
                full_synced_at=(now if full else state.full_synced_at),
                last_synced_at=now,
                latest_release_date=_max_iso_date(
                    state.latest_release_date,
                    state.pending_latest_release_date,
                ),
                pending_latest_release_date=None,
            )
        self.state_store.save(actor.actor_id, state)

        numbers = [movie_number for movie_number, _ in items]
        logger.info(
            "R18.dev actor movies page actor_id={} actor_name={} phase={} "
            "actress_ids={} offset={} emitted={} next_cursor={}",
            actor.actor_id,
            actor.name,
            "full" if full else "incremental",
            list(actress_ids),
            offset,
            len(numbers),
            next_cursor,
        )
        return PluginActorMoviePage(
            movie_numbers=numbers,
            next_cursor=next_cursor,
        )

    def _load_state(
        self,
        actor: PluginActorRef,
        fingerprint: str,
        actress_ids: tuple[int, ...],
    ) -> ActorSyncState:
        state = self.state_store.get(actor.actor_id)
        if state is None:
            return ActorSyncState(
                fingerprint=fingerprint,
                resolved_actress_ids=actress_ids,
            )
        if state.fingerprint != fingerprint:
            logger.info(
                "R18.dev actor state reset actor_id={} actor_name={} "
                "reason=identity_changed",
                actor.actor_id,
                actor.name,
            )
            return ActorSyncState(
                fingerprint=fingerprint,
                resolved_actress_ids=actress_ids,
            )
        # 数据集更新后该演员新增了匹配到的 actress_id（如改名），重置全量水位以补齐漏片。
        if state.resolved_actress_ids and set(actress_ids) - set(
            state.resolved_actress_ids
        ):
            logger.info(
                "R18.dev actor state reset actor_id={} actor_name={} "
                "reason=new_actress_ids old={} new={}",
                actor.actor_id,
                actor.name,
                list(state.resolved_actress_ids),
                list(actress_ids),
            )
            return replace(
                state,
                resolved_actress_ids=actress_ids,
                full_synced_at=None,
            )
        return state

    @staticmethod
    def _parse_cursor(cursor: str | None) -> int:
        if cursor is None:
            return 0
        try:
            offset = int(cursor)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"无效的演员影片游标: {cursor}") from exc
        if offset < 0:
            raise ValueError(f"无效的演员影片游标: {cursor}")
        return offset

    def _incremental_cutoff(
        self, latest_release_date: str | None
    ) -> str | None:
        latest = _parse_iso_date(latest_release_date)
        if latest is None:
            return None
        return (latest - timedelta(days=self.lookback_days)).isoformat()
