"""JavDB token 的跨进程文件缓存。"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from .errors import JavdbAuthError
from .state import exclusive_file_lock, read_json, write_json_atomic

TOKEN_STATE_VERSION = 1
LOGIN_FAILURE_COOLDOWN_SECONDS = 30.0
JWT_EXPIRY_SKEW_SECONDS = 30.0


@dataclass(frozen=True)
class JavdbAuthState:
    version: int
    token: str | None
    account_fingerprint: str
    obtained_at: float | None
    expires_at: float | None
    last_failure_at: float | None
    last_failure_detail: str | None


def javdb_account_fingerprint(
    host: str,
    username: str | None,
    password: str | None,
) -> str:
    raw = "\0".join((host.strip(), (username or "").strip(), password or ""))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def jwt_expires_at(token: str) -> float | None:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        value = claims.get("exp")
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str) and value.strip():
            return float(value)
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    return None


def _optional_float(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _optional_str(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value[:300]
    return None


def _state_from_payload(payload: Any) -> JavdbAuthState | None:
    if not isinstance(payload, dict) or payload.get("version") != TOKEN_STATE_VERSION:
        return None
    token = payload.get("token")
    account_fingerprint = payload.get("account_fingerprint")
    if token is not None and not isinstance(token, str):
        return None
    if not isinstance(account_fingerprint, str) or not account_fingerprint:
        return None
    return JavdbAuthState(
        version=TOKEN_STATE_VERSION,
        token=token or None,
        account_fingerprint=account_fingerprint,
        obtained_at=_optional_float(payload.get("obtained_at")),
        expires_at=_optional_float(payload.get("expires_at")),
        last_failure_at=_optional_float(payload.get("last_failure_at")),
        last_failure_detail=_optional_str(payload.get("last_failure_detail")),
    )


class JavdbAuthManager:
    """API / APS 共用的 JavDB token 缓存。"""

    def __init__(
        self,
        path: Path,
        *,
        failure_cooldown_seconds: float = LOGIN_FAILURE_COOLDOWN_SECONDS,
        lock_timeout_seconds: float = 90.0,
        clock: Callable[[], float] = time.time,
    ):
        self.path = path
        self.lock_path = path.with_suffix(".lock")
        self.failure_cooldown_seconds = failure_cooldown_seconds
        self.lock_timeout_seconds = lock_timeout_seconds
        self._clock = clock
        self._thread_lock = threading.RLock()

    def get_token(
        self,
        login: Callable[[], str],
        *,
        account_fingerprint: str,
    ) -> str:
        state = self._read_state()
        token = self._valid_token(state, account_fingerprint)
        if token:
            return token

        with self._thread_lock:
            state = self._read_state()
            token = self._valid_token(state, account_fingerprint)
            if token:
                return token
            try:
                with exclusive_file_lock(
                    self.lock_path, timeout_seconds=self.lock_timeout_seconds
                ):
                    state = self._read_state()
                    token = self._valid_token(state, account_fingerprint)
                    if token:
                        return token
                    if self._failure_is_active(state, account_fingerprint):
                        detail = state.last_failure_detail or "unknown"
                        raise JavdbAuthError(
                            f"login temporarily skipped after a recent failure: {detail}"
                        )
                    try:
                        token = login()
                    except JavdbAuthError as exc:
                        self._write_state(
                            JavdbAuthState(
                                version=TOKEN_STATE_VERSION,
                                token=None,
                                account_fingerprint=account_fingerprint,
                                obtained_at=None,
                                expires_at=None,
                                last_failure_at=self._clock(),
                                last_failure_detail=str(exc)[:300],
                            )
                        )
                        raise
                    self._write_state(
                        JavdbAuthState(
                            version=TOKEN_STATE_VERSION,
                            token=token,
                            account_fingerprint=account_fingerprint,
                            obtained_at=self._clock(),
                            expires_at=jwt_expires_at(token),
                            last_failure_at=None,
                            last_failure_detail=None,
                        )
                    )
                    logger.info(
                        "JavDB token refreshed process={} token_len={}",
                        _process_role(),
                        len(token),
                    )
                    return token
            except TimeoutError as exc:
                raise JavdbAuthError(str(exc)) from exc

    def invalidate(self, token: str | None, *, account_fingerprint: str) -> None:
        if not token:
            return
        with self._thread_lock:
            try:
                with exclusive_file_lock(
                    self.lock_path, timeout_seconds=self.lock_timeout_seconds
                ):
                    state = self._read_state()
                    if (
                        state is None
                        or state.account_fingerprint != account_fingerprint
                        or state.token != token
                    ):
                        return
                    self._write_state(
                        JavdbAuthState(
                            version=TOKEN_STATE_VERSION,
                            token=None,
                            account_fingerprint=account_fingerprint,
                            obtained_at=None,
                            expires_at=None,
                            last_failure_at=None,
                            last_failure_detail=None,
                        )
                    )
            except TimeoutError as exc:
                raise JavdbAuthError(str(exc)) from exc

    def _valid_token(
        self,
        state: JavdbAuthState | None,
        account_fingerprint: str,
    ) -> str | None:
        if state is None or state.account_fingerprint != account_fingerprint:
            return None
        if not state.token:
            return None
        now = self._clock()
        if state.expires_at is not None and state.expires_at <= now + JWT_EXPIRY_SKEW_SECONDS:
            return None
        return state.token

    def _failure_is_active(
        self,
        state: JavdbAuthState | None,
        account_fingerprint: str,
    ) -> bool:
        if (
            state is None
            or state.account_fingerprint != account_fingerprint
            or state.last_failure_at is None
        ):
            return False
        return self._clock() - state.last_failure_at < self.failure_cooldown_seconds

    def _read_state(self) -> JavdbAuthState | None:
        payload = read_json(self.path)
        state = _state_from_payload(payload)
        if payload is not None and state is None:
            logger.warning(
                "JavDB token state has unsupported schema path={}", self.path
            )
        return state

    def _write_state(self, state: JavdbAuthState) -> None:
        write_json_atomic(self.path, asdict(state))


def _process_role() -> str:
    import sys

    args = " ".join(sys.argv).lower()
    if "uvicorn" in args:
        return "api"
    if " aps" in f" {args}" or args.endswith("aps"):
        return "aps"
    return "runtime"
