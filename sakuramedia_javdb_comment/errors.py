"""插件内部错误类型。"""

from __future__ import annotations


class JavdbError(RuntimeError):
    """JavDB 插件错误基类。"""


class JavdbAuthError(JavdbError):
    """登录或登录态刷新失败。"""

    def __init__(self, message: str, *, localized: bool = False):
        self.localized = localized
        super().__init__(message)


class JavdbAuthRequiredError(JavdbAuthError):
    """需要登录但账号未配置，或匿名请求被拒绝。"""


class JavdbRequestError(JavdbError):
    """JavDB API 请求失败。"""

    def __init__(self, message: str, *, status_code: int | None = None):
        self.status_code = status_code
        super().__init__(message)
