"""JavDB API 客户端：登录、重试与评论读取。"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from .auth import JavdbAuthManager, javdb_account_fingerprint
from .captcha import CaptchaOcrError, CaptchaRecognizer
from .errors import (
    JavdbAuthError,
    JavdbAuthRequiredError,
    JavdbRequestError,
)
from .id_cache import JavdbIdCache
from .plugin_paths import plugin_root
from .translations import Translator
from .utils import normalize_movie_number


def _login_token(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    token = data.get("token") if isinstance(data, dict) else None
    return token if isinstance(token, str) and token else None


def _login_message(body: Any) -> str:
    if not isinstance(body, dict):
        return "login response missing token"
    return str(body.get("message") or "login response missing token")


def _captcha_required(body: Any) -> bool:
    if not isinstance(body, dict):
        return False
    action = str(body.get("action") or "")
    message = str(body.get("message") or "")
    return action in {"UpgradeRequired", "CaptchaRequired"} or any(
        marker in message
        for marker in ("驗證碼", "验证码", "更新 App", "更新App", "update the app")
    )


def _invalid_captcha(body: Any) -> bool:
    if not isinstance(body, dict):
        return False
    action = str(body.get("action") or "")
    message = str(body.get("message") or "")
    return action in {"InvalidCaptcha", "CaptchaError"} or any(
        marker in message for marker in ("驗證碼錯誤", "验证码错误")
    )


class JavdbClient:
    API_PATH_SESSIONS = "/api/v1/sessions"
    API_PATH_CAPTCHA = "/api/v1/auth/captcha"
    API_PATH_SEARCH = "/api/v2/search"
    API_PATH_MOVIE_REVIEWS = "/api/v1/movies/{javdb_id}/reviews"

    RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
    CAPTCHA_MAX_ATTEMPTS = 3

    DEVICE = {
        "device_name": "Android",
        "device_model": "Android",
        "platform": "android",
        "system_version": "9",
        "app_channel": "official",
        "app_version": "official",
        "app_version_number": "1.9.29",
    }
    DEVICE_UUID_NAMESPACE = uuid.UUID("5374dc5e-0f98-5235-9845-76cbc0ced71f")
    # 验证码登录使用 App 当前版本参数；业务接口仍沿用上面的 DEVICE。
    CAPTCHA_DEVICE = {
        "device_name": "Pixel",
        "device_model": "Pixel 6",
        "platform": "android",
        "system_version": "13",
        "app_channel": "official",
        "app_version": "official",
        "app_version_number": "1.9.43",
    }

    SEARCH_PARAMS = {
        "from_recent": "false",
        "type": "movie",
        "movie_type": "all",
        "movie_sort_by": "relevance",
        "movie_filter_by": "all",
        "page": 1,
        "limit": 24,
    }
    REVIEW_PARAMS = {
        "page": 1,
        "limit": 20,
    }
    def __init__(
        self,
        *,
        host: str,
        username: str,
        password: str,
        data_dir: Path,
        timeout_seconds: float,
        max_retries: int,
        i18n: Translator,
        http_client: httpx.Client | None = None,
        captcha_recognizer: CaptchaRecognizer | None = None,
    ):
        self.host = host
        self.username = username
        self.password = password
        self.i18n = i18n
        self.max_retries = max_retries
        state_dir = data_dir / "javdb"
        self._auth = JavdbAuthManager(state_dir / "session.json")
        self._id_cache = JavdbIdCache(state_dir / "ids.json")
        self._captcha = captcha_recognizer or CaptchaRecognizer(plugin_root())
        self._account_fingerprint = javdb_account_fingerprint(
            host, username, password
        )
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(
            timeout=httpx.Timeout(
                timeout_seconds,
                connect=min(10.0, timeout_seconds),
            ),
            follow_redirects=True,
        )

    @property
    def account_configured(self) -> bool:
        return bool(self.username and self.password)

    def close(self) -> None:
        self._release_captcha_session()
        if self._owns_http:
            self._http.close()

    def find_movie(self, movie_number: str) -> dict[str, Any] | None:
        normalized = normalize_movie_number(movie_number)
        if not normalized:
            return None
        payload = self._request_api_json(
            "GET",
            self.API_PATH_SEARCH,
            query_params={"q": normalized, **self.SEARCH_PARAMS},
            auth="required",
        )
        data = payload.get("data")
        movies = data.get("movies") if isinstance(data, dict) else None
        if not isinstance(movies, list):
            return None
        for movie in sorted(
            (item for item in movies if isinstance(item, dict)),
            key=lambda item: str(item.get("release_date") or ""),
            reverse=True,
        ):
            if normalize_movie_number(movie.get("number")) == normalized:
                javdb_id = str(movie.get("id") or "").strip()
                if javdb_id:
                    self._id_cache.set(movie_number, javdb_id)
                return movie
        return None

    def get_movie_id(
        self, movie_number: str, *, refresh: bool = False
    ) -> str | None:
        if not refresh:
            cached = self._id_cache.get(movie_number)
            if cached:
                return cached
        movie = self.find_movie(movie_number)
        if movie is None:
            return None
        javdb_id = str(movie.get("id") or "").strip()
        return javdb_id or None

    def invalidate_movie_id(self, movie_number: str) -> None:
        self._id_cache.invalidate(movie_number)

    def get_movie_reviews_by_number(
        self,
        movie_number: str,
        *,
        page: int,
        limit: int,
        sort_by: str,
    ) -> list[dict[str, Any]] | None:
        javdb_id = self.get_movie_id(movie_number)
        if javdb_id is None:
            return None
        try:
            return self.get_movie_reviews(
                javdb_id,
                page=page,
                limit=limit,
                sort_by=sort_by,
            )
        except JavdbRequestError as exc:
            if exc.status_code != 404:
                raise
            self.invalidate_movie_id(movie_number)
            javdb_id = self.get_movie_id(movie_number, refresh=True)
            if javdb_id is None:
                return None
            return self.get_movie_reviews(
                javdb_id,
                page=page,
                limit=limit,
                sort_by=sort_by,
            )

    def get_movie_reviews(
        self,
        javdb_id: str,
        *,
        page: int,
        limit: int,
        sort_by: str,
    ) -> list[dict[str, Any]]:
        params = {
            **self.REVIEW_PARAMS,
            "page": page,
            "limit": limit,
            "sort_by": sort_by,
        }
        payload = self._request_api_json(
            "GET",
            self.API_PATH_MOVIE_REVIEWS,
            path_params={"javdb_id": javdb_id},
            query_params=params,
            auth="on_demand",
        )
        data = payload.get("data")
        reviews = data.get("reviews") if isinstance(data, dict) else None
        if not isinstance(reviews, list):
            raise JavdbRequestError(
                self.i18n.t(
                    "errors.request_failed",
                    detail=f"missing reviews javdb_id={javdb_id}",
                )
            )
        return [review for review in reviews if isinstance(review, dict)]

    def _request_api_json(
        self,
        method: str,
        path: str,
        *,
        path_params: dict[str, Any] | None = None,
        query_params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        auth: str = "on_demand",
    ) -> dict[str, Any]:
        url = self._build_api_url(
            path=path,
            path_params=path_params,
            query_params=query_params,
        )
        token = self._ensure_logged_in() if auth == "required" else None
        for attempt in range(2):
            request_headers = dict(headers or {})
            if token:
                request_headers["authorization"] = f"Bearer {token}"
            try:
                payload = self._request_raw(
                    method,
                    url,
                    data=data,
                    headers=request_headers or None,
                )
            except JavdbRequestError as exc:
                if exc.status_code not in (401, 403):
                    raise
                if auth == "none" or not self.account_configured:
                    self._raise_auth_required()
                if attempt == 0:
                    self._auth.invalidate(
                        token, account_fingerprint=self._account_fingerprint
                    )
                    token = self._ensure_logged_in()
                    continue
                self._raise_auth_required()

            if not isinstance(payload, dict):
                raise JavdbRequestError(
                    self.i18n.t(
                        "errors.request_failed",
                        detail="response is not a JSON object",
                    )
                )
            if self._is_auth_required_payload(payload):
                if auth == "none" or not self.account_configured:
                    self._raise_auth_required()
                if attempt == 0:
                    self._auth.invalidate(
                        token, account_fingerprint=self._account_fingerprint
                    )
                    token = self._ensure_logged_in()
                    continue
                self._raise_auth_required()
            if payload.get("success") != 1:
                detail = payload.get("message") or (
                    f"unexpected success={payload.get('success')}"
                )
                raise JavdbRequestError(
                    self.i18n.t("errors.request_failed", detail=str(detail))
                )
            return payload
        self._raise_auth_required()
        raise AssertionError("unreachable")

    def _request_raw(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        last_detail = "request failed"
        for attempt in range(self.max_retries + 1):
            request_headers = self._base_headers()
            if headers:
                request_headers.update(headers)
            try:
                response = self._http.request(
                    method,
                    url,
                    data=data,
                    headers=request_headers,
                )
            except httpx.RequestError as exc:
                last_detail = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    time.sleep(min(2.0, 0.5 * (2**attempt)))
                    continue
                raise JavdbRequestError(
                    self.i18n.t("errors.request_failed", detail=last_detail)
                ) from exc
            if (
                response.status_code in self.RETRYABLE_STATUS_CODES
                and attempt < self.max_retries
            ):
                time.sleep(min(2.0, 0.5 * (2**attempt)))
                continue
            if response.status_code >= 400:
                raise JavdbRequestError(
                    self.i18n.t(
                        "errors.request_failed",
                        detail=f"HTTP {response.status_code}",
                    ),
                    status_code=response.status_code,
                )
            try:
                return response.json()
            except json.JSONDecodeError as exc:
                raise JavdbRequestError(
                    self.i18n.t(
                        "errors.request_failed",
                        detail="response body is not valid JSON",
                    )
                ) from exc
        raise JavdbRequestError(
            self.i18n.t("errors.request_failed", detail=last_detail)
        )

    def _ensure_logged_in(self) -> str:
        if not self.account_configured:
            raise JavdbAuthRequiredError(
                self.i18n.t("errors.auth_required")
            )
        try:
            return self._auth.get_token(
                self._login,
                account_fingerprint=self._account_fingerprint,
            )
        except JavdbAuthError as exc:
            if exc.localized:
                raise
            raise JavdbAuthError(
                self.i18n.t(
                    "errors.auth_failed",
                    default="JavDB login failed: {detail}",
                    detail=str(exc),
                ),
                localized=True,
            ) from exc

    def _request_auth_raw(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        # 认证链路将 401/403 统一转为 JavdbAuthError，确保触发登录失败冷却。
        try:
            return self._request_raw(
                method,
                url,
                data=data,
                headers=headers,
            )
        except JavdbRequestError as exc:
            if exc.status_code in (401, 403):
                raise JavdbAuthError(f"HTTP {exc.status_code}") from exc
            raise

    def _login(self) -> str:
        url = self._build_api_url(path=self.API_PATH_SESSIONS)
        payload = {
            "username": self.username,
            "password": self.password,
            **self._device_payload(),
        }
        body = self._request_auth_raw(
            "POST",
            url,
            data=payload,
            headers={
                "user-agent": "Dart/3.5 (dart:io)",
                "Content-Type": "multipart/form-data",
            },
        )
        token = _login_token(body)
        if token:
            return token
        if not _captcha_required(body):
            raise JavdbAuthError(_login_message(body))
        return self._login_with_captcha()

    def _login_with_captcha(self) -> str:
        """按 App 新登录协议取图、本地识别并提交，识别失败时换图重试。"""
        detail = ""
        try:
            for _attempt in range(self.CAPTCHA_MAX_ATTEMPTS):
                captcha_key, image = self._fetch_login_captcha()
                try:
                    captcha = self._captcha.recognize(image)
                except CaptchaOcrError as exc:
                    detail = self._format_captcha_error(exc)
                    if exc.recoverable:
                        continue
                    raise JavdbAuthError(
                        self.i18n.t(
                            "errors.captcha_unavailable",
                            default="JavDB captcha recognition is unavailable: {detail}",
                            detail=detail,
                        ),
                        localized=True,
                    ) from exc
                body = self._request_auth_raw(
                    "POST",
                    self._build_api_url(
                        path=self.API_PATH_SESSIONS,
                        query_params=self._captcha_public_params(),
                    ),
                    data={
                        "username": self.username,
                        "password": self.password,
                        "captcha_key": captcha_key,
                        "captcha": captcha,
                    },
                    headers={"user-agent": "Dart/3.5 (dart:io)"},
                )
                token = _login_token(body)
                if token:
                    return token
                detail = _login_message(body)
                if not _invalid_captcha(body):
                    raise JavdbAuthError(detail)
        finally:
            self._release_captcha_session()
        raise JavdbAuthError(
            self.i18n.t(
                "errors.captcha_failed",
                default=(
                    "JavDB captcha recognition failed after {attempts} attempts: {detail}"
                ),
                attempts=self.CAPTCHA_MAX_ATTEMPTS,
                detail=detail,
            ),
            localized=True,
        )

    def _fetch_login_captcha(self) -> tuple[str, bytes]:
        body = self._request_auth_raw(
            "POST",
            self._build_api_url(
                path=self.API_PATH_CAPTCHA,
                query_params=self._captcha_public_params(),
            ),
            headers={"user-agent": "Dart/3.5 (dart:io)"},
        )
        if not isinstance(body, dict):
            raise self._invalid_captcha_response("response is not a JSON object")
        data = body.get("data")
        if body.get("success") == 0 or not isinstance(data, dict):
            detail = str(body.get("message") or body.get("action") or "missing data")
            raise self._invalid_captcha_response(detail)
        captcha_key = data.get("captcha_key")
        image = data.get("image")
        if not isinstance(captcha_key, str) or not captcha_key:
            raise self._invalid_captcha_response("missing captcha_key")
        if not isinstance(image, str) or not image:
            raise self._invalid_captcha_response("missing image")
        encoded = image.strip()
        if encoded.startswith("data:") and "," in encoded:
            encoded = encoded.split(",", 1)[1].strip()
        encoded = "".join(encoded.split())
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (TypeError, ValueError) as exc:
            raise self._invalid_captcha_response("invalid base64 image") from exc
        if not raw:
            raise self._invalid_captcha_response("empty image")
        return captcha_key, raw

    def _format_captcha_error(self, exc: CaptchaOcrError) -> str:
        if not exc.code:
            return str(exc)
        return self.i18n.t(
            f"errors.captcha.{exc.code}",
            default=str(exc),
            detail=exc.detail or "",
        )

    def _invalid_captcha_response(self, detail: str) -> JavdbAuthError:
        return JavdbAuthError(
            self.i18n.t(
                "errors.captcha.response_invalid",
                default="invalid captcha response ({detail})",
                detail=detail,
            )
        )

    def _release_captcha_session(self) -> None:
        close = getattr(self._captcha, "close", None)
        if callable(close):
            close()

    def _captcha_public_params(self) -> dict[str, str]:
        return {**self.CAPTCHA_DEVICE, "device_uuid": self._device_uuid()}

    def _device_payload(self) -> dict[str, str]:
        return {"device_uuid": self._device_uuid(), **self.DEVICE}

    def _device_uuid(self) -> str:
        return str(uuid.uuid5(self.DEVICE_UUID_NAMESPACE, self.username or ""))

    def _base_headers(self) -> dict[str, str]:
        return {
            "connection": "keep-alive",
            "accept-language": "zh-TW",
            "host": self.host,
            "jdsignature": self._sign(),
        }

    def _sign(self) -> str:
        timestamp = int(time.time())
        secret = (
            f"{timestamp}"
            "71cf27bb3c0bcdf207b64abecddc970098c7421ee7203b9cdae54478478a199e7d5a6e1a57691123c1a931c057842fb73ba3b3c83bcd69c17ccf174081e3d8aa"
        )
        signature = hashlib.md5(secret.encode()).hexdigest()
        return f"{timestamp}.lpw6vgqzsp.{signature}"

    def _build_api_url(
        self,
        *,
        path: str,
        path_params: dict[str, Any] | None = None,
        query_params: dict[str, Any] | None = None,
    ) -> str:
        resolved_path = path.format(**(path_params or {}))
        url = f"https://{self.host}{resolved_path}"
        if not query_params:
            return url
        return f"{url}?{urlencode(query_params, quote_via=quote, safe=':-')}"

    def _raise_auth_required(self) -> None:
        raise JavdbAuthRequiredError(
            self.i18n.t("errors.auth_required")
        )

    @staticmethod
    def _is_auth_required_payload(payload: dict[str, Any]) -> bool:
        if payload.get("success") == 1:
            return False
        action = str(payload.get("action") or "")
        message = str(payload.get("message") or "")
        return action == "JWTVerificationError" or any(
            marker in message for marker in ("請登錄", "请登录", "請先登錄", "请先登录")
        )
