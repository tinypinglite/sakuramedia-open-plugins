"""JavDB 登录验证码本地识别（ddddocr common_old ONNX）。

模型与字符表随插件分发；运行时只依赖宿主已有的 Pillow/numpy 和插件声明的
onnxruntime。
"""

from __future__ import annotations

import io
import json
import math
import threading
from pathlib import Path
from typing import Any

ALPHABET = "abcdefghijklmnopqrstuvwxyz"
ANSWER_LENGTH = 5
INPUT_HEIGHT = 64
MODEL_FILENAME = "captcha_model.onnx"
CHARSET_FILENAME = "captcha_charset.json"


class CaptchaOcrError(RuntimeError):
    """验证码识别依赖缺失、模型损坏或单张图片解码失败。"""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        detail: str | None = None,
        recoverable: bool = False,
    ):
        self.code = code
        self.detail = detail
        self.recoverable = recoverable
        super().__init__(message)


class CaptchaRecognizer:
    """加载随插件分发的 ONNX 模型，输出固定 5 位小写字母。"""

    def __init__(self, root: Path):
        self._root = Path(root)
        self._lock = threading.Lock()
        self._session: Any = None
        self._input_name = ""
        self._indices: list[int] = []
        self._vocabulary = 0

    def close(self) -> None:
        """释放 ONNX 推理会话，避免在长驻后端进程中持续占用内存。"""
        with self._lock:
            self._session = None
            self._input_name = ""
            self._indices = []
            self._vocabulary = 0

    def recognize(self, image: bytes) -> str:
        """识别 JavDB 验证码；失败时抛出 ``CaptchaOcrError``。"""
        session, input_name, indices, vocabulary = self._ensure_session()
        try:
            import numpy as np
            from PIL import Image
        except ImportError as exc:  # pragma: no cover - 环境问题
            raise CaptchaOcrError(
                f"captcha dependency unavailable: {exc}",
                code="dependency_missing",
                detail=str(exc),
            ) from exc

        try:
            with Image.open(io.BytesIO(image)) as handle:
                handle.seek(0)
                if "A" in handle.getbands() or (
                    handle.mode == "P" and "transparency" in handle.info
                ):
                    rgba = handle.convert("RGBA")
                    background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    frame = Image.alpha_composite(background, rgba).convert("L")
                else:
                    frame = handle.convert("L")
                width = int(frame.width * (INPUT_HEIGHT / frame.height))
                if width <= 0:
                    raise CaptchaOcrError(
                        "captcha image has invalid dimensions",
                        code="image_invalid",
                        recoverable=True,
                    )
                resampling = getattr(Image, "Resampling", Image).LANCZOS
                resized = frame.resize((width, INPUT_HEIGHT), resampling)
                pixels = np.asarray(resized, dtype=np.float32) / 255.0
        except CaptchaOcrError:
            raise
        except (OSError, ValueError, EOFError, Image.DecompressionBombError) as exc:
            raise CaptchaOcrError(
                "captcha image cannot be decoded",
                code="image_invalid",
                detail=str(exc),
                recoverable=True,
            ) from exc

        inputs = pixels.reshape(1, 1, INPUT_HEIGHT, width)
        try:
            outputs = session.run(None, {input_name: inputs})
        except Exception as exc:  # onnxruntime 的异常类型随版本变化
            raise CaptchaOcrError(
                f"captcha inference failed: {exc}",
                code="inference_failed",
                detail=str(exc),
            ) from exc
        if not outputs:
            raise CaptchaOcrError(
                "captcha model returned empty outputs",
                code="inference_failed",
                detail="empty outputs",
            )
        logits = outputs[0]
        if (
            not isinstance(logits, np.ndarray)
            or logits.ndim != 3
            or logits.shape[1] != 1
            or int(logits.shape[2]) != vocabulary
            or int(logits.shape[0]) <= 0
        ):
            shape = getattr(logits, "shape", type(logits).__name__)
            raise CaptchaOcrError(
                f"unexpected captcha model output shape: {shape}",
                code="inference_failed",
                detail=f"shape={shape}",
            )
        scores = logits[:, 0, indices].astype(np.float64)
        return _decode(scores.tolist())

    def _ensure_session(self) -> tuple[Any, str, list[int], int]:
        with self._lock:
            if self._session is not None:
                return (
                    self._session,
                    self._input_name,
                    self._indices,
                    self._vocabulary,
                )
            try:
                import onnxruntime
            except ImportError as exc:
                raise CaptchaOcrError(
                    "onnxruntime is not installed",
                    code="onnxruntime_missing",
                ) from exc
            model_path = self._root / MODEL_FILENAME
            charset_path = self._root / CHARSET_FILENAME
            try:
                charset = json.loads(charset_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise CaptchaOcrError(
                    f"captcha charset file is missing or corrupt: {exc}",
                    code="charset_invalid",
                    detail=str(exc),
                ) from exc
            if not isinstance(charset, list):
                raise CaptchaOcrError(
                    "captcha charset must be a JSON array",
                    code="charset_invalid",
                    detail="expected a JSON array",
                )
            symbols = [""] + list(ALPHABET)
            indices: list[int] = []
            for symbol in symbols:
                try:
                    indices.append(charset.index(symbol))
                except ValueError as exc:
                    raise CaptchaOcrError(
                        f"captcha charset missing symbol: {symbol!r}",
                        code="charset_invalid",
                        detail=f"missing symbol {symbol!r}",
                    ) from exc
            if not model_path.is_file():
                raise CaptchaOcrError(
                    f"captcha model file is missing: {MODEL_FILENAME}",
                    code="model_load_failed",
                    detail=f"missing {MODEL_FILENAME}",
                )
            options = onnxruntime.SessionOptions()
            options.intra_op_num_threads = 1
            options.inter_op_num_threads = 1
            # 后端长驻容器启用 jemalloc 且登录低频，关闭 arena 避免长期驻留内存块。
            options.enable_cpu_mem_arena = False
            options.enable_mem_pattern = False
            try:
                session = onnxruntime.InferenceSession(
                    str(model_path),
                    sess_options=options,
                    providers=["CPUExecutionProvider"],
                )
                model_inputs = session.get_inputs()
                if not model_inputs:
                    raise RuntimeError("model has no inputs")
                input_name = str(model_inputs[0].name)
            except Exception as exc:
                raise CaptchaOcrError(
                    f"captcha model failed to load: {exc}",
                    code="model_load_failed",
                    detail=str(exc),
                ) from exc
            self._input_name = input_name
            self._indices = indices
            self._vocabulary = len(charset)
            self._session = session
            return session, input_name, indices, len(charset)


def _decode(frames: list[list[float]]) -> str:
    """在帧级对数得分上回溯固定 5 字符的最大 CTC 路径。"""
    symbols = len(ALPHABET) + 1
    states = (ANSWER_LENGTH + 1) * symbols
    negative = float("-inf")
    scores = [negative] * states
    scores[0] = 0.0
    predecessors: list[list[int]] = []
    emits: list[list[bool]] = []
    for frame in frames:
        current = [negative] * states
        previous = [0] * states
        extended = [False] * states
        for count in range(ANSWER_LENGTH + 1):
            offset = count * symbols
            best = 0
            for symbol in range(1, symbols):
                if scores[offset + symbol] > scores[offset + best]:
                    best = symbol
            current[offset] = scores[offset + best] + frame[0]
            previous[offset] = offset + best
            if count == 0:
                continue
            for symbol in range(1, symbols):
                state = offset + symbol
                source = state
                extend = False
                for alternative in range(symbols):
                    candidate = (count - 1) * symbols + alternative
                    if alternative != symbol and scores[candidate] > scores[source]:
                        source = candidate
                        extend = True
                current[state] = scores[source] + frame[symbol]
                previous[state] = source
                extended[state] = extend
        scores = current
        predecessors.append(previous)
        emits.append(extended)
    last = ANSWER_LENGTH * symbols
    for state in range(last + 1, states):
        if scores[state] > scores[last]:
            last = state
    if not math.isfinite(scores[last]):
        raise CaptchaOcrError(
            "failed to decode 5-letter captcha",
            code="decode_failed",
            recoverable=True,
        )
    output: list[str] = []
    for frame_index in range(len(frames) - 1, -1, -1):
        if emits[frame_index][last]:
            output.append(ALPHABET[last % symbols - 1])
        last = predecessors[frame_index][last]
    if len(output) != ANSWER_LENGTH:
        raise CaptchaOcrError(
            "failed to decode 5-letter captcha",
            code="decode_failed",
            recoverable=True,
        )
    output.reverse()
    return "".join(output)
