"""R18.dev 离线 SQLite 数据集清单校验、多源回退下载与原子替换。"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, field_validator

EXPECTED_SCHEMA_VERSION = 1
DATASET_FILENAME = "r18dev.sqlite3"
STATE_FILENAME = "dataset-state.json"
DEFAULT_GITHUB_MIRROR_PREFIXES: tuple[str, ...] = (
    "https://gh-proxy.com/",
    "https://gh-proxy.org/",
    "https://hk.gh-proxy.com/",
)
_GITHUB_HOSTS = frozenset({"github.com", "raw.githubusercontent.com"})
_CONNECT_TIMEOUT_CAP_SECONDS = 10.0
_STREAM_CHUNK_BYTES = 1024 * 1024
_PROGRESS_REPORT_BYTES = 4 * 1024 * 1024
_USER_AGENT = "SakuraMedia-R18Dev-Plugin/0.1"


class Translator(Protocol):
    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class DatasetSyncError(RuntimeError):
    """离线数据集拉取、校验或替换失败。"""


class DatasetManifest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = Field(ge=1)
    dump_date: str = Field(min_length=8, max_length=32)
    download_url: str = Field(min_length=1, max_length=2048)
    gzip_sha256: str = Field(min_length=64, max_length=64)
    sqlite_sha256: str = Field(min_length=64, max_length=64)
    gzip_size_bytes: int = Field(default=0, ge=0)
    sqlite_size_bytes: int = Field(default=0, ge=0)
    video_count: int = Field(default=0, ge=0)

    @field_validator("gzip_sha256", "sqlite_sha256")
    @classmethod
    def _normalize_sha256(cls, value: str) -> str:
        cleaned = (value or "").strip().lower()
        if len(cleaned) != 64 or not all(ch in "0123456789abcdef" for ch in cleaned):
            raise ValueError("invalid sha256 digest")
        return cleaned


class DatasetState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = EXPECTED_SCHEMA_VERSION
    dump_date: str
    sqlite_sha256: str
    video_count: int = 0
    synced_at: str


def dataset_db_path(data_dir: Path) -> Path:
    return Path(data_dir) / DATASET_FILENAME


def dataset_state_path(data_dir: Path) -> Path:
    return Path(data_dir) / STATE_FILENAME


def load_dataset_state(data_dir: Path) -> DatasetState | None:
    path = dataset_state_path(data_dir)
    if not path.is_file():
        return None
    try:
        return DatasetState.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _normalize_prefix(prefix: str) -> str:
    cleaned = (prefix or "").strip()
    return f"{cleaned.rstrip('/')}/" if cleaned else ""


def _candidate_entries(
    url: str,
    *,
    mirror_url_prefix: str = "",
    fallback_mirrors: Sequence[str] = DEFAULT_GITHUB_MIRROR_PREFIXES,
) -> tuple[tuple[str, str], ...]:
    """生成 ``(mirror_prefix, candidate_url)`` 候选序列。"""
    cleaned_url = (url or "").strip()
    if not cleaned_url:
        return ()
    host = (urlsplit(cleaned_url).hostname or "").lower()
    if host not in _GITHUB_HOSTS:
        return (("", cleaned_url),)

    entries: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(prefix: str, candidate: str) -> None:
        if candidate not in seen:
            seen.add(candidate)
            entries.append((prefix, candidate))

    custom = _normalize_prefix(mirror_url_prefix)
    if custom:
        _add(custom, f"{custom}{cleaned_url}")
    _add("", cleaned_url)
    for mirror in fallback_mirrors:
        prefix = _normalize_prefix(mirror)
        if prefix:
            _add(prefix, f"{prefix}{cleaned_url}")
    return tuple(entries)


def build_candidate_urls(
    url: str,
    *,
    mirror_url_prefix: str = "",
    fallback_mirrors: Sequence[str] = DEFAULT_GITHUB_MIRROR_PREFIXES,
) -> tuple[str, ...]:
    """为 GitHub 地址构造「用户首选镜像（如有）→ GitHub 直链 → 内置公共镜像」候选链。

    非 GitHub 域名（例如用户自建 R2 或自定义镜像站）原样返回，不再套代理前缀。
    """
    return tuple(
        candidate
        for _, candidate in _candidate_entries(
            url,
            mirror_url_prefix=mirror_url_prefix,
            fallback_mirrors=fallback_mirrors,
        )
    )


def _write_state_atomic(data_dir: Path, state: DatasetState) -> None:
    target = dataset_state_path(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{STATE_FILENAME}.{uuid4().hex}.tmp"
    try:
        tmp_path.write_text(
            json.dumps(state.model_dump(mode="json"), ensure_ascii=False, indent=2)
            + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _verify_sqlite_readable(db_path: Path) -> int:
    """确认 SQLite 结构完整并返回 ``videos`` 表记录数。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        meta = dict(conn.execute("SELECT key, value FROM _meta").fetchall())
        if str(meta.get("schema_version") or "") != str(EXPECTED_SCHEMA_VERSION):
            raise ValueError(
                f"unexpected dataset schema_version={meta.get('schema_version')!r}"
            )
        count_row = conn.execute("SELECT COUNT(*) FROM videos").fetchone()
        return int(count_row[0]) if count_row else 0
    finally:
        conn.close()


def _resolve_download_url(manifest_url: str, raw_download_url: str) -> str:
    resolved = urljoin(manifest_url, raw_download_url.strip())
    parsed = urlsplit(resolved)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"invalid dataset download_url: {resolved!r}")
    return resolved


class DatasetSyncService:
    """拉取、校验并原子更新本地 R18.dev 精简 SQLite 数据集。"""

    def __init__(
        self,
        *,
        data_dir: Path,
        manifest_url: str,
        timeout_seconds: float,
        download_timeout_seconds: float,
        i18n: Translator,
        mirror_url_prefix: str = "",
        fallback_mirrors: Sequence[str] = DEFAULT_GITHUB_MIRROR_PREFIXES,
        client: httpx.Client | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.manifest_url = manifest_url
        self.timeout_seconds = timeout_seconds
        self.download_timeout_seconds = download_timeout_seconds
        self.i18n = i18n
        self.mirror_url_prefix = mirror_url_prefix
        self.fallback_mirrors = tuple(fallback_mirrors)
        self._injected_client = client
        self._lock = threading.Lock()

    def _emit(
        self,
        reporter: Any | None,
        *,
        current: int,
        total: int,
        text: str,
        summary_patch: dict[str, Any] | None = None,
    ) -> None:
        if reporter is None:
            return
        reporter.emit(
            current=current,
            total=total,
            text=text,
            summary_patch=summary_patch,
        )

    def _http_client(self, read_timeout: float) -> httpx.Client:
        if self._injected_client is not None:
            return self._injected_client
        # 收紧建连超时，国内直连不通 GitHub 时快速切换到回退镜像。
        connect_timeout = min(_CONNECT_TIMEOUT_CAP_SECONDS, float(self.timeout_seconds))
        return httpx.Client(
            timeout=httpx.Timeout(
                connect=connect_timeout,
                read=read_timeout,
                write=self.timeout_seconds,
                pool=self.timeout_seconds,
            ),
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
        )

    def _parse_manifest_payload(self, payload: Any) -> DatasetManifest:
        try:
            manifest = DatasetManifest.model_validate(payload)
        except ValueError as exc:
            raise DatasetSyncError(
                self.i18n.t(
                    "errors.dataset_manifest_invalid",
                    default="R18.dev dataset manifest is invalid or uses an unsupported schema version",
                )
            ) from exc
        if manifest.schema_version != EXPECTED_SCHEMA_VERSION:
            raise DatasetSyncError(
                self.i18n.t(
                    "errors.dataset_manifest_invalid",
                    default="R18.dev dataset manifest is invalid or uses an unsupported schema version",
                )
            )
        return manifest

    def fetch_manifest(self) -> DatasetManifest:
        manifest, _ = self._fetch_manifest_with_mirror()
        return manifest

    def _fetch_manifest_with_mirror(self) -> tuple[DatasetManifest, str]:
        candidates = _candidate_entries(
            self.manifest_url,
            mirror_url_prefix=self.mirror_url_prefix,
            fallback_mirrors=self.fallback_mirrors,
        )
        client = self._http_client(self.timeout_seconds)
        should_close = self._injected_client is None
        last_error: DatasetSyncError | None = None
        try:
            for mirror_prefix, candidate_url in candidates:
                try:
                    response = client.get(candidate_url)
                    response.raise_for_status()
                    payload = response.json()
                    return self._parse_manifest_payload(payload), mirror_prefix
                except httpx.HTTPError as exc:
                    last_error = DatasetSyncError(f"获取数据集清单失败: {exc}")
                    logger.warning(
                        "R18.dev 数据集清单请求失败，尝试下一候选源 host={} detail={}",
                        urlsplit(candidate_url).netloc,
                        exc,
                    )
                except ValueError as exc:
                    last_error = DatasetSyncError(
                        self.i18n.t(
                            "errors.dataset_manifest_invalid",
                            default="R18.dev dataset manifest is invalid or uses an unsupported schema version",
                        )
                    )
                    logger.warning(
                        "R18.dev 数据集清单解析失败，尝试下一候选源 host={} detail={}",
                        urlsplit(candidate_url).netloc,
                        exc,
                    )
                except DatasetSyncError as exc:
                    last_error = exc
                    logger.warning(
                        "R18.dev 数据集清单校验失败，尝试下一候选源 host={} detail={}",
                        urlsplit(candidate_url).netloc,
                        exc,
                    )
        finally:
            if should_close:
                client.close()
        assert last_error is not None
        raise last_error

    def _is_already_current(self, manifest: DatasetManifest) -> bool:
        db_path = dataset_db_path(self.data_dir)
        state = load_dataset_state(self.data_dir)
        if state is None or not db_path.is_file():
            return False
        if (
            state.schema_version != EXPECTED_SCHEMA_VERSION
            or state.sqlite_sha256 != manifest.sqlite_sha256
        ):
            return False
        try:
            _verify_sqlite_readable(db_path)
        except (sqlite3.Error, ValueError, OSError):
            return False
        return True

    def sync(self, *, reporter: Any | None = None) -> dict[str, Any]:
        with self._lock:
            return self._sync_locked(reporter=reporter)

    def _sync_locked(self, *, reporter: Any | None = None) -> dict[str, Any]:
        self._emit(
            reporter,
            current=0,
            total=100,
            text=self.i18n.t(
                "jobs.sync_dataset.checking",
                default="Checking R18.dev dataset manifest",
            ),
        )
        manifest, winning_mirror = self._fetch_manifest_with_mirror()
        if self._is_already_current(manifest):
            result = {
                "status": "up_to_date",
                "dump_date": manifest.dump_date,
                "video_count": manifest.video_count,
                "downloaded_bytes": 0,
            }
            self._emit(
                reporter,
                current=100,
                total=100,
                text=self.i18n.t(
                    "jobs.sync_dataset.up_to_date",
                    default="Local dataset is already up to date ({dump_date}, {video_count} videos)",
                    dump_date=manifest.dump_date,
                    video_count=manifest.video_count,
                ),
                summary_patch=result,
            )
            logger.info(
                "R18.dev 数据集已是最新 dump_date={} videos={}",
                manifest.dump_date,
                manifest.video_count,
            )
            return result

        try:
            download_url = _resolve_download_url(
                self.manifest_url, manifest.download_url
            )
        except ValueError as exc:
            raise DatasetSyncError(
                self.i18n.t(
                    "errors.dataset_manifest_invalid",
                    default="R18.dev dataset manifest is invalid or uses an unsupported schema version",
                )
            ) from exc

        self.data_dir.mkdir(parents=True, exist_ok=True)
        target_db = dataset_db_path(self.data_dir)
        candidates = build_candidate_urls(
            download_url,
            mirror_url_prefix=winning_mirror,
            fallback_mirrors=self.fallback_mirrors,
        )
        last_error: DatasetSyncError | None = None

        for candidate_url in candidates:
            token = uuid4().hex
            gz_tmp = self.data_dir / f".{DATASET_FILENAME}.{token}.gz.tmp"
            db_tmp = self.data_dir / f".{DATASET_FILENAME}.{token}.sqlite3.tmp"
            try:
                gz_sha256, downloaded_bytes = self._download_gzip(
                    download_url=candidate_url,
                    gz_tmp=gz_tmp,
                    manifest=manifest,
                    reporter=reporter,
                )
                if gz_sha256 != manifest.gzip_sha256:
                    raise DatasetSyncError(
                        self.i18n.t(
                            "errors.dataset_checksum_mismatch",
                            default="R18.dev dataset checksum verification failed (SHA-256 mismatch)",
                        )
                    )

                self._emit(
                    reporter,
                    current=85,
                    total=100,
                    text=self.i18n.t(
                        "jobs.sync_dataset.unpacking",
                        default="Verifying and extracting dataset ({dump_date})",
                        dump_date=manifest.dump_date,
                    ),
                )
                sqlite_sha256 = self._decompress_gzip(gz_tmp=gz_tmp, db_tmp=db_tmp)
                if sqlite_sha256 != manifest.sqlite_sha256:
                    raise DatasetSyncError(
                        self.i18n.t(
                            "errors.dataset_checksum_mismatch",
                            default="R18.dev dataset checksum verification failed (SHA-256 mismatch)",
                        )
                    )

                try:
                    actual_count = _verify_sqlite_readable(db_tmp)
                except (sqlite3.Error, ValueError, OSError) as exc:
                    raise DatasetSyncError(
                        self.i18n.t(
                            "errors.dataset_corrupted",
                            default="Local R18.dev dataset file is corrupted or unreadable",
                        )
                    ) from exc

                os.replace(db_tmp, target_db)
                state = DatasetState(
                    schema_version=EXPECTED_SCHEMA_VERSION,
                    dump_date=manifest.dump_date,
                    sqlite_sha256=sqlite_sha256,
                    video_count=actual_count,
                    synced_at=datetime.now(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    ),
                )
                _write_state_atomic(self.data_dir, state)
            except DatasetSyncError as exc:
                last_error = exc
                logger.warning(
                    "R18.dev 数据集下载或校验失败，尝试下一候选源 host={} detail={}",
                    urlsplit(candidate_url).netloc,
                    exc,
                )
                continue
            finally:
                gz_tmp.unlink(missing_ok=True)
                db_tmp.unlink(missing_ok=True)

            source_host = urlsplit(candidate_url).netloc
            result = {
                "status": "updated",
                "dump_date": manifest.dump_date,
                "video_count": actual_count,
                "downloaded_bytes": downloaded_bytes,
                "source_host": source_host,
            }
            self._emit(
                reporter,
                current=100,
                total=100,
                text=self.i18n.t(
                    "jobs.sync_dataset.completed",
                    default="Dataset sync completed ({dump_date}, {video_count} videos)",
                    dump_date=manifest.dump_date,
                    video_count=actual_count,
                ),
                summary_patch=result,
            )
            logger.info(
                "R18.dev 数据集同步完成 dump_date={} videos={} downloaded_bytes={} source_host={}",
                manifest.dump_date,
                actual_count,
                downloaded_bytes,
                source_host,
            )
            return result

        assert last_error is not None
        raise last_error

    def _download_gzip(
        self,
        *,
        download_url: str,
        gz_tmp: Path,
        manifest: DatasetManifest,
        reporter: Any | None,
    ) -> tuple[str, int]:
        client = self._http_client(self.download_timeout_seconds)
        should_close = self._injected_client is None
        digest = hashlib.sha256()
        downloaded = 0
        next_report = _PROGRESS_REPORT_BYTES
        try:
            with client.stream("GET", download_url) as response:
                response.raise_for_status()
                header_len = int(response.headers.get("content-length") or 0)
                total_bytes = header_len or manifest.gzip_size_bytes
                total_mb = (
                    f"{total_bytes / 1048576:.1f}" if total_bytes > 0 else "?"
                )
                with gz_tmp.open("wb") as handle:
                    for chunk in response.iter_bytes(_STREAM_CHUNK_BYTES):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        digest.update(chunk)
                        downloaded += len(chunk)
                        if downloaded >= next_report:
                            next_report = downloaded + _PROGRESS_REPORT_BYTES
                            pct = (
                                min(80, max(5, int(downloaded * 80 / total_bytes)))
                                if total_bytes > 0
                                else 40
                            )
                            self._emit(
                                reporter,
                                current=pct,
                                total=100,
                                text=self.i18n.t(
                                    "jobs.sync_dataset.downloading",
                                    default="Downloading dataset ({dump_date}, {downloaded_mb}/{total_mb} MiB)",
                                    dump_date=manifest.dump_date,
                                    downloaded_mb=f"{downloaded / 1048576:.1f}",
                                    total_mb=total_mb,
                                ),
                            )
        except httpx.HTTPError as exc:
            raise DatasetSyncError(f"下载数据集失败: {exc}") from exc
        finally:
            if should_close:
                client.close()
        return digest.hexdigest(), downloaded

    def _decompress_gzip(self, *, gz_tmp: Path, db_tmp: Path) -> str:
        digest = hashlib.sha256()
        try:
            with gzip.open(gz_tmp, "rb") as src, db_tmp.open("wb") as dst:
                while chunk := src.read(_STREAM_CHUNK_BYTES):
                    dst.write(chunk)
                    digest.update(chunk)
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            raise DatasetSyncError(
                self.i18n.t(
                    "errors.dataset_corrupted",
                    default="Local R18.dev dataset file is corrupted or unreadable",
                )
            ) from exc
        return digest.hexdigest()
