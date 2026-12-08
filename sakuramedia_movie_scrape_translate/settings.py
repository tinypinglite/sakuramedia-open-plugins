"""DMM 插件配置。"""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .translations import text_map

DEFAULT_REQUEST_TIMEOUT_SECONDS = 20.0
DEFAULT_REQUEST_INTERVAL_SECONDS = 1.0
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_API_TYPE: Literal["chat_completions", "responses"] = "chat_completions"
DEFAULT_REASONING_EFFORT: Literal[
    "none", "low", "medium", "high", "max", "auto"
] = "none"
DEFAULT_TRANSLATION_TIMEOUT_SECONDS = 60.0
DEEPSEEK_API_HOST = "api.deepseek.com"
_ENDPOINT_SUFFIXES = ("/chat/completions", "/responses")


def _field_i18n(key: str, extra: dict[str, object] | None = None) -> dict[str, object]:
    metadata: dict[str, object] = {
        "title_i18n": text_map(f"settings.{key}.title"),
        "description_i18n": text_map(f"settings.{key}.description"),
    }
    if extra:
        metadata.update(extra)
    return metadata


class DmmSettings(BaseModel):
    """DMM 请求和可选 OpenAI 兼容翻译服务的私有配置。"""

    model_config = ConfigDict(extra="forbid")

    translation_enabled: bool = Field(
        default=False,
        title="启用翻译",
        description="关闭时仅抓取并写回 DMM 日文原文；开启后将标题和简介翻译为简体中文（需填写下方 API 密钥）",
        json_schema_extra=_field_i18n("translation_enabled"),
    )
    api_key: str = Field(
        default="",
        title="API 密钥",
        description="默认使用 DeepSeek，请前往 DeepSeek 开放平台申请 API Key（以 sk- 开头）并填入此处；改用本地 Ollama 等免鉴权服务时可留空",
        json_schema_extra=_field_i18n("api_key", {"format": "password"}),
    )
    base_url: str = Field(
        default=DEFAULT_BASE_URL,
        title="翻译服务地址",
        description="OpenAI 兼容大模型服务的请求根地址，默认 DeepSeek 官方地址 https://api.deepseek.com（程序会自动拼接 /v1/chat/completions 或 /v1/responses，请勿填到具体接口路径）",
        json_schema_extra=_field_i18n("base_url"),
    )
    model: str = Field(
        default=DEFAULT_MODEL,
        title="翻译模型",
        description="默认使用 DeepSeek 高性价比模型 deepseek-flash；如更换其他服务商，请填写对应的模型 ID",
        json_schema_extra=_field_i18n("model"),
    )
    reasoning_effort: Literal["none", "low", "medium", "high", "max", "auto"] = Field(
        default=DEFAULT_REASONING_EFFORT,
        title="思考强度",
        description="控制模型思考深度：none 为关闭思考（推荐，速度最快且最省额度；DeepSeek 不传时默认会开启 high 思考），low/medium/high/max 依次增强；若接口或旧模型不支持该参数请选 auto。未手动选择且服务地址不是 DeepSeek 时，按 auto 处理",
        json_schema_extra=_field_i18n("reasoning_effort"),
    )
    api_type: Literal["chat_completions", "responses"] = Field(
        default=DEFAULT_API_TYPE,
        title="API 类型",
        description="接口协议格式，DeepSeek 及绝大多数 OpenAI 兼容服务保持默认 chat_completions 即可；仅接入纯 Responses 接口时选 responses",
        json_schema_extra=_field_i18n("api_type"),
    )
    translation_timeout_seconds: float = Field(
        default=DEFAULT_TRANSLATION_TIMEOUT_SECONDS,
        gt=0,
        le=300,
        title="翻译超时（秒）",
        description="单次调用大模型翻译的超时时间，默认 60 秒",
        json_schema_extra=_field_i18n("translation_timeout_seconds"),
    )
    request_timeout_seconds: float = Field(
        default=DEFAULT_REQUEST_TIMEOUT_SECONDS,
        gt=0,
        le=120,
        title="DMM 请求超时（秒）",
        description="抓取 DMM 网页原文时的单次请求超时时间，默认 20 秒",
        json_schema_extra=_field_i18n("request_timeout_seconds"),
    )
    request_interval_seconds: float = Field(
        default=DEFAULT_REQUEST_INTERVAL_SECONDS,
        ge=0,
        le=60,
        title="DMM 请求间隔（秒）",
        description="两次抓取 DMM 页面之间的最小等待间隔，默认 1 秒，避免请求过快被限流",
        json_schema_extra=_field_i18n("request_interval_seconds"),
    )

    @field_validator("base_url", "api_key", "model")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _default_effort_for_other_hosts(self):
        # 只有 DeepSeek 确认支持 none；未手动选择时，其他服务商（含升级前已保存的
        # 配置）不发该参数，避免不认识它的服务商返回 400 并耗尽重试次数。
        hostname = (urlsplit(self.base_url).hostname or "").lower()
        if (
            "reasoning_effort" not in self.model_fields_set
            and hostname != DEEPSEEK_API_HOST
        ):
            self.reasoning_effort = "auto"
        return self

    @model_validator(mode="after")
    def _require_translation_target(self):
        if not self.translation_enabled:
            return self
        if not self.base_url:
            raise ValueError("启用翻译时 base_url 不能为空")
        if not self.model:
            raise ValueError("启用翻译时 model 不能为空")
        parsed = urlsplit(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("base_url 必须是 http(s) 服务根地址")
        if parsed.username or parsed.password:
            raise ValueError("base_url 不能包含凭据")
        if parsed.query or parsed.fragment:
            raise ValueError("base_url 不能包含查询参数或片段")
        normalized_path = parsed.path.rstrip("/")
        if normalized_path.endswith(_ENDPOINT_SUFFIXES):
            raise ValueError(
                "base_url 请填写服务根地址，不要包含 /chat/completions 或 /responses"
            )
        # 保留既有配置将根路径 /v1 规范为服务根地址的行为。
        if normalized_path == "/v1":
            self.base_url = self.base_url.rstrip("/")[:-3]
        if (parsed.hostname or "").lower() == DEEPSEEK_API_HOST and not self.api_key:
            raise ValueError("使用 DeepSeek 服务时请填写 api_key")
        return self
