"""JavDB API 客户端：登录、重试与评论读取。"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from .auth import JavdbAuthManager, javdb_account_fingerprint
from .errors import (
    JavdbAuthError,
    JavdbAuthRequiredError,
    JavdbRequestError,
)
from .id_cache import JavdbIdCache
from .translations import Translator
from .utils import normalize_movie_number


class JavdbClient:
    API_PATH_SESSIONS = "/api/v1/sessions"
    API_PATH_SEARCH = "/api/v2/search"
    API_PATH_MOVIE_REVIEWS = "/api/v1/movies/{javdb_id}/reviews"

    RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}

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
    ):
        self.host = host
        self.username = username
        self.password = password
        self.i18n = i18n
        self.max_retries = max_retries
        state_dir = data_dir / "javdb"
        self._auth = JavdbAuthManager(state_dir / "session.json")
        self._id_cache = JavdbIdCache(state_dir / "ids.json")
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
            raise JavdbAuthError(
                self.i18n.t("errors.auth_failed", detail=str(exc))
            ) from exc

    def _login(self) -> str:
        url = self._build_api_url(path=self.API_PATH_SESSIONS)
        payload = {
            "username": self.username,
            "password": self.password,
            **self._device_payload(),
        }
        try:
            body = self._request_raw(
                "POST",
                url,
                data=payload,
                headers={
                    "user-agent": "Dart/3.5 (dart:io)",
                    "Content-Type": "multipart/form-data",
                },
            )
        except JavdbRequestError as exc:
            detail = str(exc)
            if exc.status_code in (401, 403):
                raise JavdbAuthError(detail) from exc
            raise
        token = (body.get("data") or {}).get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            message = (
                body.get("message") if isinstance(body, dict) else None
            ) or "login response missing token"
            raise JavdbAuthError(str(message))
        return token

    def _device_payload(self) -> dict[str, str]:
        device_uuid = str(
            uuid.uuid5(self.DEVICE_UUID_NAMESPACE, self.username or "")
        )
        return {"device_uuid": device_uuid, **self.DEVICE}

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
