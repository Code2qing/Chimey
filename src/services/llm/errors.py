"""原生多协议 LLM 客户端统一异常体系与状态码/传输异常映射。"""

from collections.abc import Mapping
from typing import Any

import httpx

from src.i18n import LOCALE_EN, normalize_locale
from src.services.llm.error_parsing import (
    NON_RETRYABLE_RATE_LIMIT_CODES,
    NON_RETRYABLE_RATE_LIMIT_KEYWORDS,
    ParsedLLMErrorInfo,
    extract_error_info,
    extract_error_info_from_dict,
    infer_embedded_status_code,
    is_non_retryable_rate_limit,
    parse_retry_after_header,
)

HTTPX_REQUEST_ERRORS: tuple[type[Exception], ...] = (
    httpx.HTTPError,
    httpx.InvalidURL,
)

_NON_RETRYABLE_HTTPX_ERRORS: tuple[type[Exception], ...] = (
    httpx.UnsupportedProtocol,
    httpx.InvalidURL,
    httpx.TooManyRedirects,
    httpx.DecodingError,
    httpx.LocalProtocolError,
)


class LLMError(Exception):
    """LLM 调用基础异常，携带 HTTP 状态码、退避建议与可重试标记。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        retryable: bool = False,
        error_code: str | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.retryable = retryable
        self.error_code = error_code
        self.error_type = error_type


class LLMAuthError(LLMError):
    """API Key 无效、过期或权限不足（HTTP 401 / 403，不可重试）。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            retryable=False,
            error_code=error_code,
            error_type=error_type,
        )


class LLMRateLimitError(LLMError):
    """上游限流或配额耗尽（HTTP 429；默认可重试，欠费/停用等无效场景标为不可重试）。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = 429,
        retry_after: float | None = None,
        retryable: bool = True,
        error_code: str | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            retry_after=retry_after,
            retryable=retryable,
            error_code=error_code,
            error_type=error_type,
        )


class LLMRequestError(LLMError):
    """上游请求、传输、超时或响应格式异常基类。"""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        *,
        retry_after: float | None = None,
        retryable: bool = False,
        error_code: str | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            retry_after=retry_after,
            retryable=retryable,
            error_code=error_code,
            error_type=error_type,
        )


class LLMServerError(LLMRequestError):
    """上游服务端故障（HTTP 5xx 含 529 Overloaded，默认可重试）。"""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        *,
        retry_after: float | None = None,
        retryable: bool = True,
        error_code: str | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            retry_after=retry_after,
            retryable=retryable,
            error_code=error_code,
            error_type=error_type,
        )


class LLMTimeoutError(LLMRequestError):
    """请求超时（建连/写/池/408 可重试，ReadTimeout 作为硬限制不重试）。"""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        *,
        retry_after: float | None = None,
        retryable: bool = False,
        timeout_kind: str | None = None,
        error_code: str | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            retry_after=retry_after,
            retryable=retryable,
            error_code=error_code,
            error_type=error_type,
        )
        self.timeout_kind = timeout_kind


class LLMNetworkError(LLMRequestError):
    """瞬时网络传输异常（建连失败、断流、连接重置等，默认可重试）。"""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = True,
        error_code: str | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=None,
            retryable=retryable,
            error_code=error_code,
            error_type=error_type,
        )


class LLMResponseError(LLMRequestError):
    """上游响应格式异常（HTTP 200 非 JSON 可重试；合法 JSON 缺业务字段不重试）。"""


def _extract_error_message(resp: httpx.Response) -> str:
    """从上游 JSON 或纯文本响应体提取简短可读错误信息。"""
    return extract_error_info(resp).message


def _format_status_message(
    provider_label: str,
    code: int,
    detail: str,
    en_kind: str,
    zh_kind: str,
    *,
    is_en: bool,
) -> str:
    if is_en:
        return f"{provider_label} {en_kind} (HTTP {code}): {detail}"
    return f"{provider_label} {zh_kind} (HTTP {code}): {detail}"


def _raise_mapped_status_error(
    *,
    code: int,
    info: ParsedLLMErrorInfo,
    provider_label: str,
    retry_after: float | None,
    locale: str | None = None,
) -> None:
    is_en = normalize_locale(locale) == LOCALE_EN
    common = {"error_code": info.code, "error_type": info.error_type}

    if code in (401, 403):
        msg = _format_status_message(
            provider_label, code, info.message, "authentication failed", "鉴权失败", is_en=is_en
        )
        raise LLMAuthError(msg, status_code=code, **common)

    if code == 429:
        msg = _format_status_message(
            provider_label, 429, info.message, "rate-limited", "触发限流", is_en=is_en
        )
        raise LLMRateLimitError(
            msg,
            status_code=429,
            retry_after=retry_after,
            retryable=not is_non_retryable_rate_limit(info),
            **common,
        )

    if code == 408:
        msg = _format_status_message(
            provider_label, 408, info.message, "request timeout", "请求超时", is_en=is_en
        )
        raise LLMTimeoutError(
            msg,
            status_code=408,
            retry_after=retry_after,
            retryable=True,
            timeout_kind="http_408",
            **common,
        )

    if 500 <= code <= 599:
        msg = _format_status_message(
            provider_label, code, info.message, "server error", "服务端异常", is_en=is_en
        )
        raise LLMServerError(msg, status_code=code, retry_after=retry_after, retryable=True, **common)

    msg = _format_status_message(
        provider_label, code, info.message, "request failed", "请求失败", is_en=is_en
    )
    raise LLMRequestError(msg, status_code=code, retryable=False, **common)


def raise_for_llm_status(
    resp: httpx.Response,
    provider_label: str = "LLM",
    *,
    locale: str | None = None,
) -> None:
    """将 HTTP 错误状态码映射为统一的 LLM 领域异常。"""
    if resp.is_success:
        return
    info = extract_error_info(resp)
    retry_after = parse_retry_after_header(resp.headers)
    _raise_mapped_status_error(
        code=resp.status_code,
        info=info,
        provider_label=provider_label,
        retry_after=retry_after,
        locale=locale,
    )


def raise_for_embedded_llm_error(
    data: dict[str, Any],
    provider_label: str,
    *,
    result_keys: tuple[str, ...],
    headers: Mapping[str, str] | None = None,
    locale: str | None = None,
) -> None:
    """处理中转站 HTTP 200 内嵌 {"error": ...} 的假成功响应。"""
    if any(data.get(key) for key in result_keys):
        return
    if not data.get("error"):
        return
    info = extract_error_info_from_dict(data, "HTTP 200 error")
    effective_code = infer_embedded_status_code(info)
    retry_after = parse_retry_after_header(headers)
    _raise_mapped_status_error(
        code=effective_code,
        info=info,
        provider_label=provider_label,
        retry_after=retry_after,
        locale=locale,
    )


def map_httpx_error(
    exc: httpx.HTTPError | httpx.InvalidURL,
    provider_label: str,
) -> LLMRequestError:
    """将 httpx 传输/超时/URL 异常映射为带精确 retryable 语义的 LLM 异常。"""
    timeout_map: tuple[tuple[type[httpx.HTTPError], str, str, bool], ...] = (
        (httpx.ReadTimeout, "读取响应超时", "read", False),
        (httpx.ConnectTimeout, "建立连接超时", "connect", True),
        (httpx.WriteTimeout, "发送请求超时", "write", True),
        (httpx.PoolTimeout, "连接池等待超时", "pool", True),
    )
    for err_cls, desc, kind, can_retry in timeout_map:
        if isinstance(exc, err_cls):
            return LLMTimeoutError(
                f"{provider_label} {desc}: {exc}",
                retryable=can_retry,
                timeout_kind=kind,
            )
    if isinstance(exc, httpx.TimeoutException):
        return LLMTimeoutError(f"{provider_label} 请求超时: {exc}", retryable=False, timeout_kind="other")
    if isinstance(exc, httpx.LocalProtocolError):
        # 避免 LocalProtocolError 原始消息携带非法 Authorization/x-api-key Header 值导致凭据泄漏
        return LLMRequestError(f"{provider_label} 请求头或本地 HTTP 协议格式异常", retryable=False)
    if isinstance(exc, _NON_RETRYABLE_HTTPX_ERRORS):
        return LLMRequestError(f"{provider_label} 请求配置异常: {exc}", retryable=False)
    if isinstance(exc, httpx.TransportError):
        return LLMNetworkError(f"{provider_label} 网络异常: {exc}", retryable=True)
    return LLMRequestError(f"{provider_label} HTTP 异常: {exc}", retryable=False)


__all__ = [
    "HTTPX_REQUEST_ERRORS",
    "NON_RETRYABLE_RATE_LIMIT_CODES",
    "NON_RETRYABLE_RATE_LIMIT_KEYWORDS",
    "LLMAuthError",
    "LLMError",
    "LLMNetworkError",
    "LLMRateLimitError",
    "LLMRequestError",
    "LLMResponseError",
    "LLMServerError",
    "LLMTimeoutError",
    "ParsedLLMErrorInfo",
    "is_non_retryable_rate_limit",
    "map_httpx_error",
    "parse_retry_after_header",
    "raise_for_embedded_llm_error",
    "raise_for_llm_status",
]
