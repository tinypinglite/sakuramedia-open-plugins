"""本地存储插件的 qBittorrent 下载组件与运行态客户端。"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import posixpath
import re
import secrets
import shutil
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from src.plugins.provider_protocol import (
    ConfigField,
    DownloadClientHandle,
    DownloadSourceKind,
    DownloadSubmission,
    JsonObject,
    LibraryHandle,
    ProviderDiagnosticCheck,
    ProviderDiagnosticReport,
    ProviderOperationError,
    RemoteDownloadTask,
)

from .common import (
    DOWNLOAD_SOURCE_REF_KIND,
    LOCAL_REF_VERSION,
    TranslatedErrors,
    normalize_root_path,
    reject_symlink_components,
)
from .translations import Translator, text_map

SYSTEM_TAG = "sakuramedia"
CLIENT_TAG_PREFIX = "client:"
MAX_TORRENT_BYTES = 16 * 1024 * 1024
MAX_HTTP_REDIRECTS = 5
DEAD_TORRENT_IDLE_SECONDS = 24 * 60 * 60

_BTIH_RE = re.compile(r"urn:btih:([A-Za-z0-9]+)", re.IGNORECASE)
_ALLOWED_CONFIG_KEYS = frozenset(
    {"base_url", "username", "password", "remote_save_root", "backend_import_root_path"}
)
_DEAD_HASHES_LOCK = threading.Lock()

_COMPLETED_STATES = frozenset(
    {"uploading", "stalledUP", "queuedUP", "forcedUP", "pausedUP", "stoppedUP", "checkingUP"}
)
_FAILED_STATES = frozenset({"error", "missingFiles"})
_QUEUED_STATES = frozenset({"queuedDL", "pausedDL", "stoppedDL"})
_DOWNLOADING_STATES = frozenset(
    {"downloading", "metaDL", "forceDL", "forcedDL", "allocating", "stalledDL", "checkingDL"}
)
_IDLE_CHECK_STATES = frozenset({"downloading", "stalledDL", "metaDL", "forceDL", "forcedDL"})
_AUTH_ERROR_NAMES = frozenset({"LoginFailed", "Unauthorized401Error", "Forbidden403Error"})
_RETRYABLE_ERROR_NAMES = frozenset(
    {
        "APIConnectionError",
        "HTTP5XXError",
        "TimeoutError",
        "ConnectionError",
        "ConnectError",
        "ReadTimeout",
        "ConnectTimeout",
    }
)
_MISSING_ERROR_NAMES = frozenset({"NotFound404Error", "TorrentNotFoundError"})

logger = logging.getLogger(__name__)


def _diagnostic_report(checks: list[ProviderDiagnosticCheck]) -> ProviderDiagnosticReport:
    if any(c.status == "failed" for c in checks):
        status: Literal["ok", "warning", "failed"] = "failed"
    elif any(c.status == "warning" for c in checks):
        status = "warning"
    else:
        status = "ok"
    return ProviderDiagnosticReport(status=status, checks=tuple(checks))


def _value(item: object, name: str, default: Any = None) -> Any:
    return item.get(name, default) if isinstance(item, Mapping) else getattr(item, name, default)


def _directory_entry_name(entry: object) -> str:
    if isinstance(entry, str):
        raw = entry
    elif isinstance(entry, Mapping):
        raw = entry.get("name") or entry.get("path") or ""
    else:
        raw = getattr(entry, "name", None) or getattr(entry, "path", "")
    text = str(raw or "").strip()
    return text.replace("\\", "/").rstrip("/").split("/")[-1] if text else ""


def _managed(tags: object, client_id: int) -> bool:
    values = tags if isinstance(tags, (list, tuple, set, frozenset)) else str(tags or "").split(",")
    parsed = {str(item).strip() for item in values if str(item).strip()}
    return SYSTEM_TAG in parsed and f"{CLIENT_TAG_PREFIX}{client_id}" in parsed


def canonical_btih(value: str) -> str:
    """将 40 位 hex 或 32 位 base32 BitTorrent info hash 规范为小写 40 位 hex。"""
    text = value.strip()
    if len(text) == 40:
        try:
            bytes.fromhex(text)
        except ValueError as exc:
            raise ValueError("invalid btih") from exc
        return text.lower()
    if len(text) != 32 or not re.fullmatch(r"[A-Za-z2-7]+", text):
        raise ValueError("invalid btih")
    try:
        return base64.b32decode(text.upper() + "=" * ((8 - len(text) % 8) % 8)).hex()
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid btih") from exc


def parse_hash_from_magnet(value: str) -> str:
    match = _BTIH_RE.search(unquote(value))
    if match is None:
        raise ValueError("invalid magnet")
    return canonical_btih(match.group(1))


def _is_magnet(value: str) -> bool:
    return value.strip().lower().startswith("magnet:")


def _safe_display_name(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("invalid display name")
    name = " ".join(value.replace("\x00", " ").replace("/", " ").replace("\\", " ").split())
    if not name or name in {".", ".."}:
        raise ValueError("invalid display name")
    return name


def _normalize_base_url(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("invalid base url")
    text = value.strip().rstrip("/")
    parsed = urlsplit(text)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("invalid base url")
    if parsed.username or parsed.password:
        raise ValueError("invalid base url")
    return text


def _normalize_remote_root(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("invalid remote root")
    text = value.strip()
    if not text.startswith("/") or "\x00" in text or "\\" in text or ".." in text.split("/"):
        raise ValueError("invalid remote root")
    normalized = posixpath.normpath("/" + text.lstrip("/"))
    parts = [part for part in normalized.split("/") if part]
    if normalized == "/" or not parts or any(part in {".", ".."} for part in parts):
        raise ValueError("invalid remote root")
    return normalized


def map_qb_state(raw_state: object) -> Literal["queued", "downloading", "completed", "failed"]:
    state = str(raw_state or "").strip()
    if state in _COMPLETED_STATES:
        return "completed"
    if state in _FAILED_STATES:
        return "failed"
    if state in _QUEUED_STATES:
        return "queued"
    if state in _DOWNLOADING_STATES:
        return "downloading"
    return "queued"


def _progress(value: object, *, completed: bool) -> float:
    if completed:
        return 1.0
    try:
        return min(1.0, max(0.0, float(value or 0)))
    except (TypeError, ValueError):
        return 0.0


def _torrent_hash(item: object) -> str:
    text = str(_value(item, "hash", _value(item, "info_hash", "")) or "").strip()
    return canonical_btih(text) if text else ""


def _http_status(exc: Exception) -> int | None:
    for attr in ("http_status_code", "status_code"):
        value = getattr(exc, attr, None)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                pass
    return None


def _exc_names(exc: Exception) -> set[str]:
    return {cls.__name__ for cls in type(exc).__mro__}


@dataclass(frozen=True)
class _QbClientConfig:
    base_url: str
    username: str
    password: str
    remote_save_root: str
    backend_import_root_path: str

    def to_dict(self) -> JsonObject:
        return {
            "base_url": self.base_url,
            "username": self.username,
            "password": self.password,
            "remote_save_root": self.remote_save_root,
            "backend_import_root_path": self.backend_import_root_path,
        }


def _parse_client_config(raw: object, *, strict_keys: bool = True) -> _QbClientConfig:
    if not isinstance(raw, dict):
        raise TypeError("config must be a dict")
    if strict_keys and set(raw) != _ALLOWED_CONFIG_KEYS:
        raise KeyError("invalid config fields")
    username, password = raw.get("username"), raw.get("password")
    if not isinstance(username, str) or not username.strip():
        raise ValueError("invalid username")
    if not isinstance(password, str) or not password:
        raise ValueError("invalid password")
    return _QbClientConfig(
        base_url=_normalize_base_url(raw.get("base_url")),
        username=username.strip(),
        password=password,
        remote_save_root=_normalize_remote_root(raw.get("remote_save_root")),
        backend_import_root_path=str(normalize_root_path(raw.get("backend_import_root_path"))),
    )


class QbittorrentDownloadComponent(TranslatedErrors):
    """qBittorrent 下载器的配置声明、校验、诊断与构造入口。"""

    supports_torrent_bytes = True
    supported_source_kinds: frozenset[DownloadSourceKind] = frozenset({"magnet", "torrent"})

    def __init__(self, *, data_dir: Path, i18n: object | None = None) -> None:
        self.data_dir = data_dir
        self.translations = Translator(i18n)

    config_fields = (
        ConfigField(
            key="base_url",
            label="qBittorrent 地址",
            input="text",
            required=True,
            description="qBittorrent WebUI 地址，后端会使用它进行连接测试和提交下载任务。",
            hint="例如 https://qb.example.com",
            label_i18n=text_map("settings.base_url.label"),
            description_i18n=text_map("settings.base_url.description"),
            hint_i18n=text_map("settings.base_url.hint"),
        ),
        ConfigField(
            key="username",
            label="用户名",
            input="text",
            required=True,
            description="qBittorrent WebUI 登录用户名。",
            label_i18n=text_map("settings.username.label"),
            description_i18n=text_map("settings.username.description"),
        ),
        ConfigField(
            key="password",
            label="密码",
            input="secret",
            required=True,
            description="qBittorrent WebUI 登录密码；编辑时留空表示保留已保存密码。",
            label_i18n=text_map("settings.password.label"),
            description_i18n=text_map("settings.password.description"),
        ),
        ConfigField(
            key="remote_save_root",
            label="qBittorrent 保存根目录",
            input="path",
            required=True,
            description="qBittorrent 进程看到的下载根目录，例如 /downloads。",
            hint="例如 /downloads",
            label_i18n=text_map("settings.remote_save_root.label"),
            description_i18n=text_map("settings.remote_save_root.description"),
            hint_i18n=text_map("settings.remote_save_root.hint"),
        ),
        ConfigField(
            key="backend_import_root_path",
            label="后端下载根目录",
            input="path",
            required=True,
            description="后端进程看到的同一下载根目录；必须与 qB 路径映射到同一个宿主机目录。",
            hint="例如 /mnt/qb-downloads",
            label_i18n=text_map("settings.backend_import_root_path.label"),
            description_i18n=text_map("settings.backend_import_root_path.description"),
            hint_i18n=text_map("settings.backend_import_root_path.hint"),
        ),
    )

    def prepare_client(
        self,
        *,
        submitted_config: JsonObject,
        library: LibraryHandle,
        previous: DownloadClientHandle | None,
    ) -> JsonObject:
        del library, previous
        try:
            return _parse_client_config(submitted_config, strict_keys=True).to_dict()
        except KeyError as exc:
            raise self._error("prepare_client", "invalid_config", "qb.error.invalid_config_fields") from exc
        except (OSError, TypeError, ValueError) as exc:
            raise self._error("prepare_client", "invalid_config", "qb.error.invalid_config") from exc

    def test_client(
        self, *, submitted_config: JsonObject, library: LibraryHandle
    ) -> ProviderDiagnosticReport:
        try:
            normalized = self.prepare_client(
                submitted_config=submitted_config, library=library, previous=None
            )
            provider = QbittorrentDownloadProvider(
                client=DownloadClientHandle(client_id=0, library=library, provider_config=normalized),
                data_dir=self.data_dir,
                i18n=self.translations.i18n,
            )
            return provider.run_diagnostics()
        except ProviderOperationError as exc:
            return _diagnostic_report(
                [ProviderDiagnosticCheck("provider", "failed", exc.code, exc.safe_message)]
            )
        except Exception:
            logger.exception("qBittorrent client diagnostic failed unexpectedly")
            return _diagnostic_report(
                [
                    ProviderDiagnosticCheck(
                        "provider", "failed", "provider_test_failed", self.translations.t("qb.error.client_test_failed")
                    )
                ]
            )

    def build(self, *, client: DownloadClientHandle) -> QbittorrentDownloadProvider:
        return QbittorrentDownloadProvider(
            client=client, data_dir=self.data_dir, i18n=self.translations.i18n
        )


class QbittorrentDownloadProvider(TranslatedErrors):
    def __init__(
        self, *, client: DownloadClientHandle, data_dir: Path, i18n: object | None = None
    ) -> None:
        self.translations = Translator(i18n)
        self.client_handle = client
        self.dead_hashes_path = Path(data_dir) / f"dead-qbittorrent-{client.client_id}.json"
        try:
            parsed = _parse_client_config(client.provider_config, strict_keys=False)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise self._error("build_download", "invalid_config", "qb.error.invalid_config") from exc
        self.base_url = parsed.base_url
        self.username = parsed.username
        self.password = parsed.password
        self.remote_save_root = parsed.remote_save_root
        self.backend_import_root_path = parsed.backend_import_root_path

        try:
            import qbittorrentapi

            self.client = qbittorrentapi.Client(
                host=self.base_url,
                username=self.username,
                password=self.password,
                REQUESTS_ARGS={"timeout": 30},
                VERIFY_WEBUI_CERTIFICATE=True,
                FORCE_SCHEME_FROM_HOST=True,
            )
        except Exception as exc:
            raise self._error(
                "build_download", "unavailable", "qb.error.client_unavailable", retryable=True
            ) from exc
        self._logged_in = False

    # ------------------------------------------------------------------
    # 死种黑名单与异常投影
    # ------------------------------------------------------------------

    def _dead_hashes(self) -> set[str]:
        try:
            raw = json.loads(self.dead_hashes_path.read_text(encoding="utf-8"))
            if not isinstance(raw, list):
                raise TypeError("blacklist root must be list")
            return {canonical_btih(v) for v in raw if isinstance(v, str)}
        except FileNotFoundError:
            return set()
        except (OSError, TypeError, ValueError) as exc:
            raise self._error(
                "dead_torrent_blacklist", "unavailable", "qb.error.dead_blacklist_unavailable", retryable=True
            ) from exc

    def _mark_dead(self, info_hash: str) -> None:
        with _DEAD_HASHES_LOCK:
            hashes = self._dead_hashes()
            if info_hash in hashes:
                return
            hashes.add(info_hash)
            temp_path = self.dead_hashes_path.with_name(
                f".{self.dead_hashes_path.name}.{secrets.token_hex(8)}.tmp"
            )
            try:
                self.dead_hashes_path.parent.mkdir(parents=True, exist_ok=True)
                temp_path.write_text(json.dumps(sorted(hashes), ensure_ascii=False), encoding="utf-8")
                os.replace(temp_path, self.dead_hashes_path)
            except OSError as exc:
                raise self._error(
                    "dead_torrent_blacklist",
                    "unavailable",
                    "qb.error.dead_blacklist_unavailable",
                    retryable=True,
                ) from exc
            finally:
                temp_path.unlink(missing_ok=True)

    @staticmethod
    def _has_no_progress_for_day(item: object) -> bool:
        if str(_value(item, "state", "")).strip() not in _IDLE_CHECK_STATES:
            return False
        dlspeed, last_activity = _value(item, "dlspeed", None), _value(item, "last_activity", None)
        if isinstance(dlspeed, bool) or isinstance(last_activity, bool):
            return False
        try:
            speed, activity_at = int(dlspeed), int(last_activity)
        except (TypeError, ValueError):
            return False
        return speed == 0 and 0 < activity_at <= int(time.time()) - DEAD_TORRENT_IDLE_SECONDS

    def _login(self) -> None:
        if self._logged_in:
            return
        try:
            self.client.auth_log_in()
        except Exception as exc:
            raise self._project_qb_error("qBittorrent_login", "qb.error.login_failed", exc) from exc
        self._logged_in = True

    def _project_qb_error(self, operation: str, key: str, exc: Exception) -> ProviderOperationError:
        names, status = _exc_names(exc), _http_status(exc)
        if (names & _AUTH_ERROR_NAMES) or status in {401, 403}:
            return self._error(operation, "authentication_failed", "qb.error.authentication_failed")
        if (names & _RETRYABLE_ERROR_NAMES) or (status or 0) >= 500:
            return self._error(operation, "unavailable", key, retryable=True)
        if status is not None and 400 <= status < 500:
            return self._error(operation, "invalid_config", "qb.error.invalid_request")
        logger.warning(
            "qBittorrent operation failed client_id=%s operation=%s error_type=%s",
            self.client_handle.client_id,
            operation,
            type(exc).__name__,
        )
        return self._error(operation, "unavailable", key, retryable=True)

    # ------------------------------------------------------------------
    # 配置诊断
    # ------------------------------------------------------------------

    def _check(
        self,
        key: str,
        status: Literal["ok", "warning", "failed", "skipped"],
        code: str,
        message_key: str,
        *,
        details: JsonObject | None = None,
    ) -> ProviderDiagnosticCheck:
        return ProviderDiagnosticCheck(key, status, code, self.translations.t(message_key), details)

    def _probe_directory_mapping(
        self, remote_probe_dir: str, backend_probe_dir: Path, sentinel_name: str
    ) -> ProviderDiagnosticCheck:
        details = {"remote_path": remote_probe_dir, "backend_path": str(backend_probe_dir)}
        try:
            entries = self.client.app_get_directory_content(remote_probe_dir)
            names = {name for entry in entries if (name := _directory_entry_name(entry))}
        except Exception as exc:  # noqa: BLE001 - qB SDK 异常类型随版本变化
            projected = self._project_qb_error("directory_mapping", "qb.error.directory_read_failed", exc)
            return ProviderDiagnosticCheck(
                "directory_mapping", "failed", projected.code, projected.safe_message, details
            )
        if sentinel_name in names:
            return self._check(
                "directory_mapping", "ok", "directory_mapping_matched", "qb.diagnostic.mapping_ok", details=details
            )
        return self._check(
            "directory_mapping", "failed", "directory_mapping_mismatch", "qb.diagnostic.mapping_mismatch", details=details
        )

    def _probe_hardlink(self, sentinel_path: Path, media_probe_dir: Path, hardlink_path: Path) -> ProviderDiagnosticCheck:
        try:
            media_probe_dir.mkdir(parents=True, exist_ok=True)
            reject_symlink_components(media_probe_dir)
            if not media_probe_dir.is_dir():
                raise OSError("diagnostic path is not a directory")
            os.link(sentinel_path, hardlink_path)
            s_stat, t_stat = sentinel_path.stat(), hardlink_path.stat()
            if (s_stat.st_dev, s_stat.st_ino) != (t_stat.st_dev, t_stat.st_ino):
                raise OSError("hardlink identity mismatch")
            return self._check("hardlink", "ok", "hardlink_supported", "qb.diagnostic.hardlink_ok")
        except (OSError, ValueError):
            return self._check("hardlink", "warning", "hardlink_unavailable", "qb.diagnostic.hardlink_unavailable")

    def run_diagnostics(self) -> ProviderDiagnosticReport:
        try:
            self._login()
            version = self.client.app_version()
            web_api_version = self.client.app_web_api_version()
        except Exception as exc:  # noqa: BLE001 - qB SDK 异常类型随版本变化
            projected = (
                exc
                if isinstance(exc, ProviderOperationError)
                else self._project_qb_error("qBittorrent_connection", "qb.error.connection_test_failed", exc)
            )
            return _diagnostic_report(
                [
                    ProviderDiagnosticCheck("qbittorrent_connection", "failed", projected.code, projected.safe_message),
                    self._check("directory_mapping", "skipped", "connection_failed", "qb.diagnostic.connection_failed_mapping"),
                    self._check("hardlink", "skipped", "connection_failed", "qb.diagnostic.connection_failed_hardlink"),
                ]
            )

        checks = [
            self._check(
                "qbittorrent_connection",
                "ok",
                "connected",
                "qb.diagnostic.connected",
                details={
                    "version": str(version) if version is not None else None,
                    "web_api_version": str(web_api_version) if web_api_version is not None else None,
                },
            )
        ]
        backend_root = Path(self.backend_import_root_path)
        try:
            media_root = normalize_root_path(self.client_handle.library.provider_config.get("media_root_path"))
        except (TypeError, ValueError, OSError):
            checks.extend(
                (
                    self._check("directory_mapping", "failed", "invalid_media_root", "qb.diagnostic.invalid_media_root"),
                    self._check("hardlink", "skipped", "mapping_failed", "qb.diagnostic.media_root_invalid_hardlink"),
                )
            )
            return _diagnostic_report(checks)

        if not backend_root.exists() or not backend_root.is_dir():
            checks.extend(
                (
                    self._check(
                        "directory_mapping",
                        "failed",
                        "backend_root_not_accessible",
                        "qb.diagnostic.backend_root_missing",
                        details={"backend_root": str(backend_root)},
                    ),
                    self._check("hardlink", "skipped", "mapping_failed", "qb.diagnostic.backend_root_unavailable_hardlink"),
                )
            )
            return _diagnostic_report(checks)

        probe_id = secrets.token_hex(12)
        backend_diag_root = backend_root / ".sakuramedia-diagnostics"
        media_diag_root = media_root / ".sakuramedia-diagnostics"
        backend_probe_dir = backend_diag_root / probe_id
        media_probe_dir = media_diag_root / probe_id
        sentinel_path = backend_probe_dir / "sentinel.txt"
        hardlink_path = media_probe_dir / "sentinel.link"
        remote_probe_dir = posixpath.join(self.remote_save_root, ".sakuramedia-diagnostics", probe_id)
        backend_diag_existed, media_diag_existed = backend_diag_root.exists(), media_diag_root.exists()
        cleanup_errors: list[str] = []

        try:
            reject_symlink_components(backend_diag_root)
            reject_symlink_components(media_diag_root)
            backend_probe_dir.mkdir(parents=True, exist_ok=False)
            sentinel_path.write_text("sakuramedia download diagnostic\n", encoding="utf-8")
            mapping_check = self._probe_directory_mapping(remote_probe_dir, backend_probe_dir, sentinel_path.name)
            checks.append(mapping_check)
            if mapping_check.status == "ok":
                checks.append(self._probe_hardlink(sentinel_path, media_probe_dir, hardlink_path))
            else:
                checks.append(
                    self._check("hardlink", "skipped", "mapping_failed", "qb.diagnostic.mapping_failed_hardlink")
                )
        except (OSError, ValueError):
            checks.extend(
                (
                    self._check("directory_mapping", "failed", "diagnostic_filesystem_error", "qb.diagnostic.backend_write_failed"),
                    self._check("hardlink", "skipped", "mapping_failed", "qb.diagnostic.probe_create_failed"),
                )
            )
        finally:
            for path in (hardlink_path, sentinel_path):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    cleanup_errors.append("file")
            for path in (media_probe_dir, backend_probe_dir):
                try:
                    path.rmdir()
                except OSError:
                    pass
            for path, existed in ((media_diag_root, media_diag_existed), (backend_diag_root, backend_diag_existed)):
                if not existed and path.exists():
                    try:
                        path.rmdir()
                    except OSError:
                        cleanup_errors.append("directory")

        if cleanup_errors:
            checks.append(
                self._check("cleanup", "warning", "diagnostic_cleanup_incomplete", "qb.diagnostic.cleanup_incomplete")
            )
        return _diagnostic_report(checks)

    # ------------------------------------------------------------------
    # 种子解析、提交、列表与删除
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_torrent_hash(payload: bytes) -> str:
        try:
            import libtorrent as lt

            return canonical_btih(str(lt.torrent_info(payload).info_hash()))
        except Exception as exc:
            raise ValueError("invalid torrent file") from exc

    def _resolve_http_source(self, url: str) -> tuple[Literal["magnet", "torrent"], str | bytes]:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError("invalid torrent url")
        try:
            with httpx.Client(timeout=120.0, follow_redirects=False, trust_env=False) as http_client:
                request_url = url
                for _ in range(MAX_HTTP_REDIRECTS):
                    with http_client.stream("GET", request_url) as response:
                        if response.is_redirect:
                            location = response.headers.get("location")
                            if not location:
                                raise self._error("submit", "unsupported", "qb.error.redirect_location_invalid")
                            request_url = urljoin(request_url, location)
                            if _is_magnet(request_url):
                                return "magnet", request_url
                            next_parsed = urlsplit(request_url)
                            if next_parsed.scheme.lower() not in {"http", "https"} or not next_parsed.netloc:
                                raise self._error("submit", "unsupported", "qb.error.redirect_unsupported")
                            continue

                        status = int(response.status_code)
                        if status == 404:
                            raise self._error("submit", "source_not_found", "qb.error.torrent_not_found")
                        if status >= 500:
                            raise self._error(
                                "submit", "unavailable", "qb.error.torrent_service_unavailable", retryable=True
                            )
                        if not 200 <= status < 300:
                            raise self._error("submit", "unsupported", "qb.error.torrent_url_unsupported")

                        content_length = response.headers.get("content-length")
                        if content_length is not None:
                            try:
                                if int(content_length) > MAX_TORRENT_BYTES:
                                    raise self._error("submit", "unsupported", "qb.error.torrent_too_large")
                            except ValueError:
                                raise self._error("submit", "unsupported", "qb.error.torrent_response_invalid") from None

                        chunks: list[bytes] = []
                        total = 0
                        for chunk in response.iter_bytes():
                            total += len(chunk)
                            if total > MAX_TORRENT_BYTES:
                                raise self._error("submit", "unsupported", "qb.error.torrent_too_large")
                            chunks.append(chunk)
                        return "torrent", b"".join(chunks)
                raise self._error("submit", "unsupported", "qb.error.too_many_redirects")
        except ProviderOperationError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise self._error("submit", "unavailable", "qb.error.torrent_download_failed", retryable=True) from exc

    def _resolve_source(
        self, source_uri: str, torrent_bytes: bytes | None = None
    ) -> tuple[str, Literal["magnet", "torrent"], str | bytes]:
        if torrent_bytes is not None:
            if len(torrent_bytes) > MAX_TORRENT_BYTES:
                raise self._error("submit", "unsupported", "qb.error.torrent_too_large")
            try:
                return self._parse_torrent_hash(torrent_bytes), "torrent", torrent_bytes
            except ValueError as exc:
                raise self._error("submit", "invalid_config", "qb.error.invalid_torrent") from exc
        if _is_magnet(source_uri):
            try:
                return parse_hash_from_magnet(source_uri), "magnet", source_uri
            except ValueError as exc:
                raise self._error("submit", "invalid_config", "qb.error.invalid_magnet") from exc
        try:
            kind, payload = self._resolve_http_source(source_uri)
            if kind == "magnet":
                assert isinstance(payload, str)
                return parse_hash_from_magnet(payload), "magnet", payload
            assert isinstance(payload, bytes)
            return self._parse_torrent_hash(payload), "torrent", payload
        except ProviderOperationError:
            raise
        except ValueError as exc:
            raise self._error("submit", "invalid_config", "qb.error.invalid_torrent") from exc

    @staticmethod
    def _add_succeeded(response: object) -> bool:
        if isinstance(response, str):
            return response.strip().lower() == "ok."
        try:
            return int(_value(response, "failure_count", 0) or 0) == 0
        except (TypeError, ValueError):
            return False

    def submit(self, *, submission: DownloadSubmission) -> RemoteDownloadTask:
        try:
            display_name = _safe_display_name(submission.display_name)
            source_uri = submission.source_uri.strip()
            if not source_uri:
                raise ValueError("empty source")
        except (AttributeError, TypeError, ValueError) as exc:
            raise self._error("submit", "invalid_config", "qb.error.invalid_submission") from exc

        info_hash, source_kind, source_payload = self._resolve_source(source_uri, submission.torrent_bytes)
        if info_hash in self._dead_hashes():
            logger.info(
                "qB torrent submission rejected because the hash is blacklisted client_id=%s info_hash=%s",
                self.client_handle.client_id,
                info_hash,
            )
            raise self._error("submit", "source_blacklisted", "qb.error.hash_blacklisted")

        tags = f"{SYSTEM_TAG},{CLIENT_TAG_PREFIX}{self.client_handle.client_id}"
        save_path = posixpath.join(self.remote_save_root, display_name)
        self._login()
        added = False
        try:
            # 显式关闭 AutoTMM，避免 qB 开启全局自动管理时忽略 save_path 而落入默认目录。
            kwargs: dict[str, Any] = {
                "tags": tags,
                "save_path": save_path,
                "rename": display_name,
                "use_auto_torrent_management": False,
            }
            kwargs["urls" if source_kind == "magnet" else "torrent_files"] = source_payload
            if not self._add_succeeded(self.client.torrents_add(**kwargs)):
                raise RuntimeError("qBittorrent rejected torrent")
            added = True
        except ProviderOperationError:
            raise
        except Exception as exc:
            is_conflict = "Conflict409Error" in _exc_names(exc) or _http_status(exc) == 409
            if not is_conflict:
                raise self._project_qb_error("submit", "qb.error.submit_failed", exc) from exc

        item = None
        attempts = 3 if added else 1
        for attempt in range(attempts):
            item = self._find(info_hash, operation="submit")
            if item is not None or attempt + 1 == attempts:
                break
            time.sleep(0.1)
        if item is None:
            raise self._error("submit", "unavailable", "qb.error.submitted_task_missing", retryable=True)
        if not _managed(_value(item, "tags", ""), self.client_handle.client_id):
            raise self._error("submit", "task_not_managed", "qb.error.existing_task_unmanaged")
        task = self._task(item)
        if task is None:
            raise self._error("submit", "unavailable", "qb.error.task_invalid", retryable=True)
        return task

    def _completed_ref(self, item: object) -> JsonObject | None:
        content_path = _value(item, "content_path", _value(item, "save_path", ""))
        if not isinstance(content_path, str) or not content_path.strip():
            return None
        if "\x00" in content_path or "\\" in content_path:
            return None
        try:
            relative = (
                PurePosixPath(posixpath.normpath(content_path.strip()))
                .relative_to(PurePosixPath(self.remote_save_root))
                .as_posix()
            )
        except ValueError:
            return None
        if not relative or relative == "." or any(p in {"", ".", ".."} for p in relative.split("/")):
            return None
        return {
            "version": LOCAL_REF_VERSION,
            "kind": DOWNLOAD_SOURCE_REF_KIND,
            "root_path": self.backend_import_root_path,
            "relative_path": relative,
        }

    def _task(self, item: object) -> RemoteDownloadTask | None:
        try:
            info_hash = _torrent_hash(item)
        except ValueError:
            return None
        if not info_hash:
            return None
        state = map_qb_state(_value(item, "state", ""))
        completed_ref = self._completed_ref(item) if state == "completed" else None
        if state == "completed" and completed_ref is None:
            state = "failed"
        return RemoteDownloadTask(
            remote_id=info_hash,
            name=str(_value(item, "name", "") or ""),
            state=state,
            progress=_progress(_value(item, "progress", 0), completed=state == "completed"),
            completed_source_ref=completed_ref,
        )

    def list_tasks(self) -> tuple[RemoteDownloadTask, ...]:
        self._login()
        try:
            items = tuple(self.client.torrents_info(tag=SYSTEM_TAG))
        except Exception as exc:
            raise self._project_qb_error("list_tasks", "qb.error.task_read_failed", exc) from exc

        result: list[RemoteDownloadTask] = []
        for item in items:
            if not _managed(_value(item, "tags", ""), self.client_handle.client_id):
                continue
            task = self._task(item)
            if task is None:
                continue
            reason = None
            if str(_value(item, "state", "")).strip() in _FAILED_STATES:
                reason = "qb_failed"
            elif self._has_no_progress_for_day(item):
                reason = "no_progress_24h"
            if reason is not None:
                try:
                    self._mark_dead(task.remote_id)
                    self.delete_task(remote_id=task.remote_id, delete_files=True)
                except ProviderOperationError as exc:
                    logger.warning(
                        "qB dead torrent cleanup failed client_id=%s info_hash=%s name=%s code=%s",
                        self.client_handle.client_id,
                        task.remote_id,
                        task.name,
                        exc.code,
                    )
                    result.append(task)
                else:
                    logger.info(
                        "qB torrent blacklisted and removed client_id=%s info_hash=%s "
                        "name=%s reason=%s state=%s dlspeed=%s last_activity=%s",
                        self.client_handle.client_id,
                        task.remote_id,
                        task.name,
                        reason,
                        _value(item, "state", None),
                        _value(item, "dlspeed", None),
                        _value(item, "last_activity", None),
                    )
                continue
            result.append(task)
        result.sort(key=lambda t: t.remote_id)
        return tuple(result)

    def _find(self, remote_id: str, *, operation: str) -> object | None:
        try:
            items = self.client.torrents_info(torrent_hashes=[remote_id])
        except Exception as exc:
            if (_exc_names(exc) & _MISSING_ERROR_NAMES) or _http_status(exc) == 404:
                return None
            raise self._project_qb_error(operation, "qb.error.task_read_failed", exc) from exc
        return next(iter(items), None)

    def delete_task(self, *, remote_id: str, delete_files: bool) -> None:
        if not isinstance(remote_id, str) or not remote_id.strip() or not isinstance(delete_files, bool):
            raise self._error("delete_task", "invalid_config", "qb.error.invalid_task_params")
        remote_id = remote_id.strip()
        self._login()
        item = self._find(remote_id, operation="delete_task")
        if item is not None and not _managed(_value(item, "tags", ""), self.client_handle.client_id):
            raise self._error("delete_task", "task_not_managed", "qb.error.task_not_managed")
        shell = self._backend_path_for_save_path(_value(item, "save_path", "")) if item is not None else None
        if item is not None:
            try:
                self.client.torrents_delete(torrent_hashes=remote_id, delete_files=delete_files)
            except Exception as exc:
                if not ((_exc_names(exc) & _MISSING_ERROR_NAMES) or _http_status(exc) == 404):
                    raise self._project_qb_error("delete_task", "qb.error.delete_task_failed", exc) from exc
        if delete_files:
            self._remove_task_directories(remote_id, preferred=shell)

    def _backend_path_for_save_path(self, value: object) -> Path | None:
        """将 qB 侧 save_path 映射为下载根下的单段任务子目录，其他情况一律忽略。"""
        if not isinstance(value, str) or not value.strip() or "\x00" in value or "\\" in value:
            return None
        try:
            relative = (
                PurePosixPath(posixpath.normpath(value.strip()))
                .relative_to(PurePosixPath(self.remote_save_root))
                .as_posix()
            )
        except ValueError:
            return None
        if not relative or relative in {".", ".."} or "/" in relative:
            return None
        candidate = Path(self.backend_import_root_path) / relative
        try:
            reject_symlink_components(candidate)
        except ValueError:
            return None
        return candidate

    def _remove_task_directories(self, remote_id: str, *, preferred: Path | None) -> None:
        if preferred is not None:
            candidates = [preferred]
        else:
            candidates = self._leftover_task_directories(remote_id)
            if len(candidates) > 1:
                logger.warning(
                    "qB task directory cleanup skipped: ambiguous matches client_id=%s info_hash=%s paths=%s",
                    self.client_handle.client_id,
                    remote_id,
                    [str(path) for path in candidates],
                )
                return
        for path in candidates:
            try:
                if path.is_symlink() or not path.is_dir():
                    continue
                reject_symlink_components(path)
                shutil.rmtree(path)
                logger.info(
                    "qB task directory removed client_id=%s info_hash=%s path=%s",
                    self.client_handle.client_id,
                    remote_id,
                    path,
                )
            except (OSError, ValueError) as exc:
                logger.warning(
                    "qB task directory cleanup failed client_id=%s info_hash=%s path=%s error=%s",
                    self.client_handle.client_id,
                    remote_id,
                    path,
                    exc,
                )

    def _leftover_task_directories(self, remote_id: str) -> list[Path]:
        try:
            normalized_hash = canonical_btih(remote_id)
        except ValueError:
            return []
        root = Path(self.backend_import_root_path)
        suffix = f"-{normalized_hash[:6]}"
        try:
            children = list(root.iterdir())
        except OSError as exc:
            logger.warning("qB leftover directory scan failed root=%s error=%s", root, exc)
            return []
        return [
            child
            for child in children
            if not child.is_symlink()
            and child.is_dir()
            and (child.name.lower() == normalized_hash or child.name.lower().endswith(suffix))
        ]
