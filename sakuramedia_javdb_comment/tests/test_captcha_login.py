from __future__ import annotations

import base64
import io
import json
import sys
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from PIL import Image

from sakuramedia_javdb_comment.captcha import (
    ALPHABET,
    CHARSET_FILENAME,
    MODEL_FILENAME,
    CaptchaOcrError,
    CaptchaRecognizer,
    _decode,
)
from sakuramedia_javdb_comment.client import JavdbClient
from sakuramedia_javdb_comment.errors import JavdbAuthError

from .helpers import FakeI18n

HOST = "jdforrepam.com"
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class FakeRecognizer:
    def __init__(self, *results: str | Exception):
        self.results = list(results)
        self.calls = 0
        self.closed = 0
        self.images: list[bytes] = []

    def recognize(self, image: bytes) -> str:
        self.calls += 1
        self.images.append(image)
        if not self.results:
            return "abcde"
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def close(self) -> None:
        self.closed += 1


@contextmanager
def _client(
    tmp_path: Path,
    handler,
    recognizer: FakeRecognizer,
) -> Iterator[JavdbClient]:
    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = JavdbClient(
        host=HOST,
        username="user",
        password="pass",
        data_dir=tmp_path,
        timeout_seconds=5,
        max_retries=0,
        i18n=FakeI18n(),
        http_client=http_client,
        captcha_recognizer=recognizer,
    )
    try:
        yield client
    finally:
        client.close()
        http_client.close()


def _captcha_payload(
    key: str = "captcha-key",
    *,
    image: str | None = None,
) -> dict[str, Any]:
    encoded = (
        image if image is not None else base64.b64encode(PNG_1X1).decode("ascii")
    )
    return {
        "success": 1,
        "data": {
            "captcha_key": key,
            "image": encoded,
        },
    }


def _upgrade_required_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "success": 0,
            "action": "UpgradeRequired",
            "message": "請更新 App 到最新版本後再試",
        },
    )


def _frame_for(symbol: str) -> list[float]:
    row = [0.0] * (len(ALPHABET) + 1)
    index = 0 if symbol == "" else 1 + ord(symbol) - ord("a")
    row[index] = 10.0
    return row


def _install_fake_onnxruntime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    logits: np.ndarray,
    created: list[dict[str, Any]] | None = None,
) -> None:
    class FakeInput:
        name = "input1"

    class FakeSessionOptions:
        intra_op_num_threads = 0
        inter_op_num_threads = 0
        enable_cpu_mem_arena = True
        enable_mem_pattern = True

    class FakeInferenceSession:
        def __init__(self, path: str, *, sess_options: Any, providers: list[str]):
            if created is not None:
                created.append(
                    {
                        "path": path,
                        "options": sess_options,
                        "providers": providers,
                    }
                )

        def get_inputs(self) -> list[FakeInput]:
            return [FakeInput()]

        def run(self, _output_names: Any, _feeds: dict[str, Any]) -> list[np.ndarray]:
            return [logits]

    module = types.ModuleType("onnxruntime")
    module.SessionOptions = FakeSessionOptions  # type: ignore[attr-defined]
    module.InferenceSession = FakeInferenceSession  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "onnxruntime", module)


def _seed_model_files(root: Path, charset: Any = None) -> None:
    if charset is None:
        charset = ["", *ALPHABET]
    (root / CHARSET_FILENAME).write_text(json.dumps(charset), encoding="utf-8")
    (root / MODEL_FILENAME).write_bytes(b"fake-onnx")


def test_decode_returns_exactly_five_letters() -> None:
    frames = [_frame_for(character) for character in "abcde"]
    assert _decode(frames) == "abcde"


def test_decode_handles_repeated_letters_separated_by_blank() -> None:
    frames = [_frame_for(symbol) for symbol in ("a", "", "a", "b", "c", "", "c")]
    assert _decode(frames) == "aabcc"


def test_decode_rejects_short_sequence_and_nan() -> None:
    with pytest.raises(CaptchaOcrError) as short_exc:
        _decode([_frame_for("a"), _frame_for("b")])
    assert short_exc.value.code == "decode_failed"
    assert short_exc.value.recoverable is True

    nan_frames = [[float("nan")] * (len(ALPHABET) + 1) for _ in range(5)]
    with pytest.raises(CaptchaOcrError) as nan_exc:
        _decode(nan_frames)
    assert nan_exc.value.code == "decode_failed"
    assert nan_exc.value.recoverable is True


def test_recognizer_reports_missing_onnxruntime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    recognizer = CaptchaRecognizer(tmp_path)
    with pytest.raises(CaptchaOcrError) as exc_info:
        recognizer.recognize(PNG_1X1)
    assert exc_info.value.code == "onnxruntime_missing"
    assert exc_info.value.recoverable is False


def test_recognizer_validates_charset_and_model_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logits = np.zeros((5, 1, len(ALPHABET) + 1), dtype=np.float32)
    _install_fake_onnxruntime(monkeypatch, logits=logits)

    recognizer = CaptchaRecognizer(tmp_path)
    with pytest.raises(CaptchaOcrError) as missing_charset:
        recognizer.recognize(PNG_1X1)
    assert missing_charset.value.code == "charset_invalid"
    assert missing_charset.value.recoverable is False

    (tmp_path / CHARSET_FILENAME).write_text(
        json.dumps(["", *ALPHABET]), encoding="utf-8"
    )
    with pytest.raises(CaptchaOcrError) as missing_model:
        recognizer.recognize(PNG_1X1)
    assert missing_model.value.code == "model_load_failed"
    assert missing_model.value.recoverable is False


def test_recognizer_decodes_rgba_image_and_closes_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_model_files(tmp_path)
    logits = np.zeros((5, 1, len(ALPHABET) + 1), dtype=np.float32)
    for index, character in enumerate("vwxyz"):
        logits[index, 0, 1 + ord(character) - ord("a")] = 10.0
    created: list[dict[str, Any]] = []
    _install_fake_onnxruntime(monkeypatch, logits=logits, created=created)

    buf = io.BytesIO()
    Image.new("RGBA", (120, 64), (255, 255, 255, 0)).save(buf, format="PNG")
    recognizer = CaptchaRecognizer(tmp_path)

    assert recognizer.recognize(buf.getvalue()) == "vwxyz"
    assert len(created) == 1
    assert created[0]["options"].enable_cpu_mem_arena is False
    assert created[0]["options"].enable_mem_pattern is False

    with pytest.raises(CaptchaOcrError) as bad_image:
        recognizer.recognize(b"not-an-image")
    assert bad_image.value.code == "image_invalid"
    assert bad_image.value.recoverable is True

    recognizer.close()
    assert recognizer._session is None


def test_recognizer_rejects_unexpected_output_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_model_files(tmp_path)
    _install_fake_onnxruntime(
        monkeypatch, logits=np.zeros((5, 2, len(ALPHABET) + 1), dtype=np.float32)
    )
    recognizer = CaptchaRecognizer(tmp_path)
    with pytest.raises(CaptchaOcrError) as exc_info:
        recognizer.recognize(PNG_1X1)
    assert exc_info.value.code == "inference_failed"
    assert exc_info.value.recoverable is False


def test_login_switches_to_captcha_flow_and_releases_session(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    data_uri = f"data:image/png;base64,{base64.b64encode(PNG_1X1).decode('ascii')}"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v1/auth/captcha":
            return httpx.Response(200, json=_captcha_payload(image=data_uri))
        body = request.content.decode("utf-8")
        if "captcha_key" in body:
            return httpx.Response(
                200, json={"success": 1, "data": {"token": "captcha-token"}}
            )
        return _upgrade_required_response()

    recognizer = FakeRecognizer("abcde")
    with _client(tmp_path, handler, recognizer) as client:
        assert client._ensure_logged_in() == "captcha-token"
        assert recognizer.calls == 1
        assert recognizer.images == [PNG_1X1]
        assert recognizer.closed == 1
        assert requests[1].url.path == "/api/v1/auth/captcha"
        assert requests[1].url.params["app_version_number"] == "1.9.43"
        captcha_body = requests[2].content.decode("utf-8")
        assert "captcha_key=captcha-key" in captcha_body
        assert "captcha=abcde" in captcha_body


def test_invalid_captcha_and_recoverable_ocr_error_retry_with_new_challenge(
    tmp_path: Path,
) -> None:
    captchas = 0
    logins = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captchas, logins
        if request.url.path == "/api/v1/auth/captcha":
            captchas += 1
            return httpx.Response(200, json=_captcha_payload(f"key-{captchas}"))
        body = request.content.decode("utf-8")
        if "captcha_key" in body:
            logins += 1
            if logins == 1:
                return httpx.Response(
                    200,
                    json={
                        "success": 0,
                        "action": "InvalidCaptcha",
                        "message": "驗證碼錯誤，請重新輸入",
                    },
                )
            return httpx.Response(200, json={"success": 1, "data": {"token": "ok"}})
        return _upgrade_required_response()

    recognizer = FakeRecognizer(
        CaptchaOcrError("bad image", code="image_invalid", recoverable=True),
        "first",
        "second",
    )
    with _client(tmp_path, handler, recognizer) as client:
        assert client._ensure_logged_in() == "ok"
        assert captchas == 3
        assert recognizer.calls == 3
        assert recognizer.closed == 1


def test_captcha_ocr_error_is_reported_without_double_prefix(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/captcha":
            return httpx.Response(200, json=_captcha_payload())
        return _upgrade_required_response()

    recognizer = FakeRecognizer(CaptchaOcrError("runner missing"))
    with _client(tmp_path, handler, recognizer) as client:
        with pytest.raises(JavdbAuthError) as exc_info:
            client._ensure_logged_in()
        assert (
            str(exc_info.value)
            == "JavDB captcha recognition is unavailable: runner missing"
        )
        assert recognizer.closed == 1


def test_captcha_attempts_are_limited(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/captcha":
            return httpx.Response(200, json=_captcha_payload())
        body = request.content.decode("utf-8")
        if "captcha_key" in body:
            return httpx.Response(
                200,
                json={
                    "success": 0,
                    "action": "InvalidCaptcha",
                    "message": "驗證碼錯誤，請重新輸入",
                },
            )
        return _upgrade_required_response()

    recognizer = FakeRecognizer("a", "b", "c", "d")
    with _client(tmp_path, handler, recognizer) as client:
        with pytest.raises(
            JavdbAuthError,
            match=r"^JavDB captcha recognition failed after 3 attempts:",
        ):
            client._ensure_logged_in()
        assert recognizer.calls == 3
        assert recognizer.closed == 1


def test_non_captcha_login_error_stops_immediately(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/captcha":
            return httpx.Response(200, json=_captcha_payload())
        body = request.content.decode("utf-8")
        if "captcha_key" in body:
            return httpx.Response(
                200, json={"success": 0, "message": "密碼錯誤"}
            )
        return _upgrade_required_response()

    recognizer = FakeRecognizer("abcde", "fghij")
    with _client(tmp_path, handler, recognizer) as client:
        with pytest.raises(JavdbAuthError, match="密碼錯誤"):
            client._ensure_logged_in()
        assert recognizer.calls == 1


def test_http_403_in_captcha_login_triggers_auth_error_and_cooldown(
    tmp_path: Path,
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path == "/api/v1/auth/captcha":
            return httpx.Response(200, json=_captcha_payload())
        body = request.content.decode("utf-8")
        if "captcha_key" in body:
            return httpx.Response(403)
        return _upgrade_required_response()

    recognizer = FakeRecognizer("abcde")
    with _client(tmp_path, handler, recognizer) as client:
        with pytest.raises(JavdbAuthError, match="HTTP 403"):
            client._ensure_logged_in()
        first_round_calls = calls
        with pytest.raises(JavdbAuthError, match="temporarily skipped"):
            client._ensure_logged_in()
        assert calls == first_round_calls


def test_captcha_endpoint_preserves_server_error_and_rejects_bad_base64(
    tmp_path: Path,
) -> None:
    def error_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/captcha":
            return httpx.Response(
                200, json={"success": 0, "message": "請求過於頻繁"}
            )
        return _upgrade_required_response()

    with (
        _client(tmp_path / "err", error_handler, FakeRecognizer()) as client,
        pytest.raises(JavdbAuthError, match="請求過於頻繁"),
    ):
        client._ensure_logged_in()

    def bad_b64_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/captcha":
            return httpx.Response(200, json=_captcha_payload(image="!!!not-base64!!!"))
        return _upgrade_required_response()

    with (
        _client(tmp_path / "b64", bad_b64_handler, FakeRecognizer()) as client,
        pytest.raises(JavdbAuthError, match="invalid base64"),
    ):
        client._ensure_logged_in()
