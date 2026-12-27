"""LLM 协议适配器工厂、共享 httpx 连接池生命周期与高层调用入口。"""

import asyncio

import httpx

from src.services.llm.anthropic import AnthropicProtocol
from src.services.llm.base import BaseLLMProtocol, build_http_timeout
from src.services.llm.gemini import GeminiProtocol
from src.services.llm.openai_compat import OpenAICompatProtocol
from src.services.llm.retry import DEFAULT_LIST_MODELS_MAX_RETRIES, build_retry_policy
from src.services.llm.types import (
    DEFAULT_LLM_TIMEOUT,
    LLMCompletionRequest,
    LLMResponse,
    RemoteModelInfo,
    normalize_llm_protocol,
)

_PROTOCOL_REGISTRY: dict[str, BaseLLMProtocol] = {
    "openai_compat": OpenAICompatProtocol(),
    "anthropic": AnthropicProtocol(),
    "gemini": GeminiProtocol(),
}

_shared_client: httpx.AsyncClient | None = None
_shared_client_loop: asyncio.AbstractEventLoop | None = None


def get_llm_protocol(protocol: str | None) -> BaseLLMProtocol:
    """按协议标识返回对应无状态适配器实例（未知值默认回退 openai_compat）。"""
    return _PROTOCOL_REGISTRY[normalize_llm_protocol(protocol)]


def get_shared_http_client() -> httpx.AsyncClient:
    """获取当前事件循环内复用的 httpx.AsyncClient 连接池（跨 loop 自动重建）。"""
    global _shared_client, _shared_client_loop
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    need_new = (
        _shared_client is None
        or _shared_client.is_closed
        or (running_loop is not None and _shared_client_loop is not running_loop)
    )
    if need_new:
        _shared_client = httpx.AsyncClient(
            timeout=build_http_timeout(DEFAULT_LLM_TIMEOUT),
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=30),
        )
        _shared_client_loop = running_loop
    return _shared_client


async def close_llm_http_clients() -> None:
    """优雅关闭共享 LLM HTTP 连接池（用于服务停机清理）。"""
    global _shared_client, _shared_client_loop
    if _shared_client is not None and not _shared_client.is_closed:
        try:
            await _shared_client.aclose()
        except RuntimeError:
            pass
    _shared_client = None
    _shared_client_loop = None


async def llm_complete(request: LLMCompletionRequest) -> LLMResponse:
    """统一入口：按 request.protocol 路由并执行带重试策略的对话补全。"""
    adapter = get_llm_protocol(request.protocol)
    client = get_shared_http_client()
    policy = build_retry_policy(request.max_retries)
    return await adapter.complete(client, request, retry_policy=policy)


async def llm_list_models(
    protocol: str | None,
    api_base: str,
    api_key: str,
    timeout: float = 15.0,
    *,
    max_retries: int = DEFAULT_LIST_MODELS_MAX_RETRIES,
) -> list[RemoteModelInfo]:
    """统一入口：拉取指定供应商的远端可用模型列表（默认最多重试 1 次）。"""
    adapter = get_llm_protocol(protocol)
    client = get_shared_http_client()
    policy = build_retry_policy(max_retries)
    return await adapter.list_models(
        client, api_base=api_base, api_key=api_key, timeout=timeout, retry_policy=policy
    )


async def llm_test_connection(
    protocol: str | None,
    model: str,
    api_base: str,
    api_key: str,
    timeout: float = 15.0,
) -> None:
    """统一入口：测试 (protocol, model, api_base, api_key) 连通性。"""
    adapter = get_llm_protocol(protocol)
    client = get_shared_http_client()
    await adapter.test_connection(
        client, model=model, api_base=api_base, api_key=api_key, timeout=timeout
    )
