"""LLM 多协议适配器抽象基类、公共内容转换与响应解析辅助函数。"""

from abc import ABC, abstractmethod
from typing import Any

import httpx

from src.services.llm.errors import LLMResponseError, raise_for_embedded_llm_error
from src.services.llm.retry import (
    DEFAULT_TEST_CONNECTION_MAX_RETRIES,
    NO_RETRY_POLICY,
    LLMRetryPolicy,
)
from src.services.llm.types import (
    DEFAULT_LLM_CONNECT_TIMEOUT,
    LLMCompletionRequest,
    LLMResponse,
    RemoteModelInfo,
)


def build_http_timeout(
    timeout: float,
    *,
    connect: float = DEFAULT_LLM_CONNECT_TIMEOUT,
) -> httpx.Timeout:
    """构造保留独立建连快速失败语义的 httpx.Timeout（避免单 float 覆写 connect）。"""
    return httpx.Timeout(timeout, connect=min(timeout, connect))


def parse_llm_json(
    resp: httpx.Response,
    provider_label: str,
    *,
    result_keys: tuple[str, ...] = (),
) -> Any:
    """解析 HTTP 2xx 响应体 JSON；非 JSON 标为可重试，顶层内嵌 error 按错误码映射。"""
    try:
        data = resp.json()
    except Exception as exc:
        raise LLMResponseError(
            f"{provider_label}返回非 JSON 响应: {exc}",
            status_code=resp.status_code,
            retryable=True,
        ) from exc
    if isinstance(data, dict):
        raise_for_embedded_llm_error(
            data,
            provider_label,
            result_keys=result_keys,
            headers=resp.headers,
        )
    return data


def parse_llm_json_object(
    resp: httpx.Response,
    provider_label: str,
    *,
    result_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    """解析并校验 HTTP 2xx JSON 对象响应（处理非 JSON 与 200 内嵌错误体）。"""
    data = parse_llm_json(resp, provider_label, result_keys=result_keys)
    if not isinstance(data, dict):
        raise LLMResponseError(
            f"{provider_label}响应格式异常（非 JSON 对象）",
            status_code=resp.status_code,
            retryable=False,
        )
    return data


def parse_data_url(url: str) -> tuple[str, str] | None:
    """解析 data:image/jpeg;base64,... 为 (mime_type, base64_data)，非 data URL 返回 None。"""
    if not url or not url.startswith("data:") or ";base64," not in url:
        return None
    header, b64_data = url.split(";base64,", 1)
    mime_type = header[5:].strip() or "image/jpeg"
    return mime_type, b64_data.strip()


def extract_text_from_content(content: Any) -> str:
    """将字符串或 OpenAI multipart content 列表提取为纯文本。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            text = item.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


class BaseLLMProtocol(ABC):
    """LLM 协议驱动抽象基类（所有协议实现仅依赖 httpx.AsyncClient）。"""

    protocol_name: str = "openai_compat"

    @abstractmethod
    async def complete(
        self,
        client: httpx.AsyncClient,
        request: LLMCompletionRequest,
        *,
        retry_policy: LLMRetryPolicy | None = None,
    ) -> LLMResponse:
        """执行单次对话补全请求并返回统一 LLMResponse。"""

    @abstractmethod
    async def list_models(
        self,
        client: httpx.AsyncClient,
        api_base: str,
        api_key: str,
        timeout: float = 15.0,
        *,
        retry_policy: LLMRetryPolicy | None = None,
    ) -> list[RemoteModelInfo]:
        """拉取上游供应商支持的模型列表。"""

    async def test_connection(
        self,
        client: httpx.AsyncClient,
        model: str,
        api_base: str,
        api_key: str,
        timeout: float = 15.0,
    ) -> None:
        """用最小 token 请求验证模型与供应商连通性（快速失败，不自动重试）。"""
        req = LLMCompletionRequest(
            protocol=self.protocol_name,
            model=model,
            messages=[{"role": "user", "content": "ping"}],
            api_base=api_base,
            api_key=api_key,
            max_tokens=16,
            timeout=timeout,
            max_retries=DEFAULT_TEST_CONNECTION_MAX_RETRIES,
        )
        await self.complete(client, req, retry_policy=NO_RETRY_POLICY)
