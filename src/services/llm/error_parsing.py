"""LLM 错误响应体解析、Retry-After 解析与重试无效 429 判定辅助函数。"""

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

_MAX_ERROR_TOKEN_LEN = 80

NON_RETRYABLE_RATE_LIMIT_CODES: frozenset[str] = frozenset(
    {
        "insufficient_quota",
        "billing_hard_limit_reached",
        "billing_not_active",
        "insufficient_balance",
        "balance_not_enough",
        "account_deactivated",
        "account_suspended",
        "invalid_api_key",
        "authentication_error",
    }
)

# 仅保留明确的余额/欠费关键词，避免误杀 Gemini RPM 限流文案（"You exceeded your current quota..."）
NON_RETRYABLE_RATE_LIMIT_KEYWORDS: tuple[str, ...] = (
    "credit balance is too low",
    "billing hard limit",
    "insufficient quota",
    "insufficient balance",
    "余额不足",
    "欠费",
    "额度已用尽",
)

_EMBEDDED_AUTH_TOKENS: frozenset[str] = frozenset(
    {
        "authentication_error",
        "permission_error",
        "invalid_api_key",
        "unauthenticated",
        "permission_denied",
    }
)

_EMBEDDED_RATE_LIMIT_TOKENS: frozenset[str] = frozenset(
    {
        "rate_limit_error",
        "rate_limit_exceeded",
        "too_many_requests",
        "resource_exhausted",
    }
)

_EMBEDDED_SERVER_TOKENS: frozenset[str] = frozenset(
    {
        "overloaded_error",
        "api_error",
        "server_error",
        "internal_error",
        "internal",
        "unavailable",
        "service_unavailable",
        "bad_gateway",
        "gateway_timeout",
    }
)


@dataclass(frozen=True, slots=True)
class ParsedLLMErrorInfo:
    """从上游错误响应体提取的结构化错误摘要。"""

    message: str
    code: str | None = None
    error_type: str | None = None
    embedded_status: int | None = None


def _lookup_header_ci(headers: Mapping[str, str] | None, target: str) -> str | None:
    if not headers:
        return None
    if isinstance(headers, httpx.Headers):
        return headers.get(target)
    target_low = target.lower()
    for key, val in headers.items():
        if key.lower() == target_low:
            return val
    return None


def _parse_positive_float(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    return val if math.isfinite(val) and val > 0 else None


def parse_retry_after_header(
    headers: Mapping[str, str] | None,
    *,
    now: float | None = None,
) -> float | None:
    """解析 Retry-After（秒数或 HTTP-date）与 retry-after-ms，非法/缺失/非正数返回 None。"""
    ms_val = _parse_positive_float(_lookup_header_ci(headers, "retry-after-ms"))
    if ms_val is not None:
        return ms_val / 1000.0

    raw = _lookup_header_ci(headers, "retry-after")
    if not raw or not raw.strip():
        return None
    sec_val = _parse_positive_float(raw)
    if sec_val is not None:
        return sec_val

    try:
        dt = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    current = time.time() if now is None else now
    delta = dt.timestamp() - current
    return delta if math.isfinite(delta) and delta > 0 else None


def _clean_token(value: Any, *, max_len: int = _MAX_ERROR_TOKEN_LEN) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text[:max_len] if text else None


def _extract_embedded_status(raw_code: Any) -> int | None:
    if isinstance(raw_code, int) and not isinstance(raw_code, bool):
        return raw_code if 400 <= raw_code <= 599 else None
    if isinstance(raw_code, str) and raw_code.strip().isdigit():
        num = int(raw_code.strip())
        return num if 400 <= num <= 599 else None
    return None


def _extract_embedded_status_from_mapping(mapping: Mapping[str, Any]) -> int | None:
    for key in ("code", "status", "status_code"):
        status = _extract_embedded_status(mapping.get(key))
        if status is not None:
            return status
    return None


def extract_error_info_from_dict(data: dict[str, Any], fallback: str) -> ParsedLLMErrorInfo:
    """从上游 JSON 对象提取错误文案、code/type 与可能内嵌的 HTTP 状态码。"""
    err = data.get("error")
    if isinstance(err, dict):
        code = _clean_token(err.get("code"))
        err_type = _clean_token(err.get("type") or err.get("status"))
        msg = _clean_token(err.get("message"), max_len=300) or err_type or code or str(err)
        embedded = _extract_embedded_status_from_mapping(err) or _extract_embedded_status_from_mapping(data)
        return ParsedLLMErrorInfo(
            message=msg[:300],
            code=code,
            error_type=err_type,
            embedded_status=embedded,
        )
    if isinstance(err, str) and err.strip():
        err_str = err.strip()
        code = _clean_token(data.get("code"))
        err_type = _clean_token(data.get("type") or data.get("status")) or _clean_token(err_str)
        msg = _clean_token(
            data.get("message") or data.get("error_description") or data.get("detail"),
            max_len=300,
        ) or err_str
        return ParsedLLMErrorInfo(
            message=msg[:300],
            code=code,
            error_type=err_type,
            embedded_status=_extract_embedded_status_from_mapping(data),
        )

    code = _clean_token(data.get("code"))
    err_type = _clean_token(data.get("type") or data.get("status"))
    msg = _clean_token(data.get("message") or data.get("detail"), max_len=300) or str(data)
    return ParsedLLMErrorInfo(
        message=(msg or fallback)[:300],
        code=code,
        error_type=err_type,
        embedded_status=_extract_embedded_status_from_mapping(data),
    )


def extract_error_info(resp: httpx.Response) -> ParsedLLMErrorInfo:
    """从 httpx.Response 提取结构化错误摘要（兼容 JSON 与纯文本响应）。"""
    fallback = f"HTTP {resp.status_code}"
    try:
        data = resp.json()
    except Exception:
        text = (resp.text or "").strip()
        return ParsedLLMErrorInfo(message=(text[:300] if text else fallback))
    if isinstance(data, dict):
        return extract_error_info_from_dict(data, fallback)
    return ParsedLLMErrorInfo(message=str(data)[:300] or fallback)


def is_non_retryable_rate_limit(info: ParsedLLMErrorInfo) -> bool:
    """排除法判定 429 是否属于重试无效类（欠费、额度耗尽、账号停用等）。"""
    tokens = {tok.lower() for tok in (info.code, info.error_type) if tok}
    if tokens & NON_RETRYABLE_RATE_LIMIT_CODES:
        return True
    if tokens & _EMBEDDED_RATE_LIMIT_TOKENS:
        return False
    msg_low = info.message.lower()
    return any(keyword in msg_low for keyword in NON_RETRYABLE_RATE_LIMIT_KEYWORDS)


def infer_embedded_status_code(info: ParsedLLMErrorInfo) -> int:
    """为 HTTP 200 内嵌 {"error": ...} 推断等效 HTTP 状态码，未知类型保留 200（不重试）。"""
    if info.embedded_status is not None:
        return info.embedded_status
    tokens = {tok.lower() for tok in (info.code, info.error_type) if tok}
    if tokens & _EMBEDDED_AUTH_TOKENS:
        return 401
    if is_non_retryable_rate_limit(info) or (tokens & _EMBEDDED_RATE_LIMIT_TOKENS):
        return 429
    if "overloaded_error" in tokens:
        return 529
    if tokens & _EMBEDDED_SERVER_TOKENS:
        return 503
    return 200
