"""原生多协议 LLM 客户端统一异常体系。"""

import httpx

from src.i18n import LOCALE_EN, normalize_locale


class LLMError(Exception):
    """LLM 调用基础异常。"""


class LLMAuthError(LLMError):
    """API Key 无效、过期或权限不足（HTTP 401 / 403）。"""


class LLMRateLimitError(LLMError):
    """上游限流或配额耗尽（HTTP 429）。"""


class LLMRequestError(LLMError):
    """其他上游请求异常（4xx / 5xx / 超时 / 响应解析失败）。"""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _extract_error_message(resp: httpx.Response) -> str:
    """从上游 JSON 或纯文本响应体提取简短可读错误信息。"""
    try:
        data = resp.json()
    except Exception:
        text = (resp.text or "").strip()
        return text[:300] if text else f"HTTP {resp.status_code}"
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("type") or err.get("status")
            if msg:
                return str(msg)[:300]
        elif isinstance(err, str) and err.strip():
            return err.strip()[:300]
        msg = data.get("message") or data.get("detail")
        if msg:
            return str(msg)[:300]
    return str(data)[:300]


def raise_for_llm_status(
    resp: httpx.Response,
    provider_label: str = "LLM",
    *,
    locale: str | None = None,
) -> None:
    """将 HTTP 错误状态码映射为统一的 LLM 领域异常。"""
    if resp.is_success:
        return
    detail = _extract_error_message(resp)
    code = resp.status_code
    is_en = normalize_locale(locale) == LOCALE_EN
    if code in (401, 403):
        msg = (
            f"{provider_label} authentication failed (HTTP {code}): {detail}"
            if is_en
            else f"{provider_label} 鉴权失败 (HTTP {code}): {detail}"
        )
        raise LLMAuthError(msg)
    if code == 429:
        msg = (
            f"{provider_label} rate-limited (HTTP 429): {detail}"
            if is_en
            else f"{provider_label} 触发限流 (HTTP 429): {detail}"
        )
        raise LLMRateLimitError(msg)
    msg = (
        f"{provider_label} request failed (HTTP {code}): {detail}"
        if is_en
        else f"{provider_label} 请求失败 (HTTP {code}): {detail}"
    )
    raise LLMRequestError(msg, status_code=code)
