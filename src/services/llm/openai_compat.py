"""OpenAI 兼容 Chat Completions 协议适配器（覆盖 OpenAI / DeepSeek / OpenRouter / 硅基流动 / 百炼 / Ollama 等）。"""

import json
from typing import Any

import httpx

from src.services.llm.base import (
    BaseLLMProtocol,
    build_http_timeout,
    parse_llm_json,
    parse_llm_json_object,
)
from src.services.llm.errors import (
    HTTPX_REQUEST_ERRORS,
    LLMResponseError,
    map_httpx_error,
    raise_for_llm_status,
)
from src.services.llm.retry import LLMRetryPolicy, execute_with_llm_retry
from src.services.llm.types import (
    LLMChoice,
    LLMCompletionRequest,
    LLMMessage,
    LLMResponse,
    LLMToolCall,
    LLMUsage,
    RemoteModelInfo,
    ToolCallFunction,
)

MAX_COMPAT_RETRIES = 3


def _build_chat_endpoint(api_base: str) -> str:
    base = api_base.strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _build_models_endpoint(api_base: str) -> str:
    base = api_base.strip().rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    if base.endswith("/models"):
        return base
    return f"{base}/models"


def _build_headers(api_key: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    clean_key = (api_key or "").strip()
    if clean_key:
        headers["Authorization"] = f"Bearer {clean_key}"
    if extra:
        headers.update(extra)
    return headers


def _sanitize_messages_for_openai(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """剥离内部跨协议保留字段（如 _thinking_blocks / _thought_signature），避免发给 OpenAI 兼容端点。"""
    cleaned: list[dict[str, Any]] = []
    for msg in messages:
        copied = {k: v for k, v in msg.items() if not k.startswith("_")}
        if isinstance(copied.get("tool_calls"), list):
            copied["tool_calls"] = [
                {k: v for k, v in tc.items() if not k.startswith("_")} if isinstance(tc, dict) else tc
                for tc in copied["tool_calls"]
            ]
        cleaned.append(copied)
    return cleaned


def _build_payload(req: LLMCompletionRequest) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": req.model.strip(),
        "messages": _sanitize_messages_for_openai(req.messages),
    }
    if req.tools:
        payload["tools"] = req.tools
        if req.tool_choice is not None:
            payload["tool_choice"] = req.tool_choice
    if req.reasoning_effort:
        payload["reasoning_effort"] = req.reasoning_effort
    if req.temperature is not None:
        payload["temperature"] = req.temperature
    if req.max_tokens is not None:
        payload["max_tokens"] = req.max_tokens
    return payload


def _parse_tool_calls(raw_calls: Any) -> list[LLMToolCall] | None:
    if not isinstance(raw_calls, list) or not raw_calls:
        return None
    parsed: list[LLMToolCall] = []
    for idx, item in enumerate(raw_calls):
        if not isinstance(item, dict):
            continue
        fn = item.get("function") or {}
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        raw_args = fn.get("arguments", "{}")
        args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
        parsed.append(
            LLMToolCall(
                id=str(item.get("id") or f"call_{idx}"),
                function=ToolCallFunction(name=name, arguments=args_str),
                type=str(item.get("type") or "function"),
            )
        )
    return parsed or None


def _parse_usage(raw_usage: Any) -> LLMUsage | None:
    if not isinstance(raw_usage, dict):
        return None
    prompt = max(0, int(raw_usage.get("prompt_tokens") or 0))
    completion = max(0, int(raw_usage.get("completion_tokens") or 0))
    details = raw_usage.get("prompt_tokens_details")
    cached = 0
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        cached = int(details.get("cached_tokens") or 0)
    elif raw_usage.get("prompt_cache_hit_tokens") is not None:
        cached = int(raw_usage.get("prompt_cache_hit_tokens") or 0)
    return LLMUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        cached_tokens=min(max(0, cached), prompt),
    )


def _parse_response(data: dict[str, Any], fallback_model: str) -> LLMResponse:
    raw_choices = data.get("choices")
    if not isinstance(raw_choices, list) or not raw_choices:
        raise LLMResponseError(
            "OpenAI 兼容接口响应缺少有效的 choices 字段",
            status_code=200,
            retryable=False,
        )
    first = raw_choices[0] if isinstance(raw_choices[0], dict) else {}
    raw_msg = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = raw_msg.get("content")
    if isinstance(content, list):
        content = "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    msg = LLMMessage(
        role=str(raw_msg.get("role") or "assistant"),
        content=content if isinstance(content, str) else ("" if content is None else str(content)),
        tool_calls=_parse_tool_calls(raw_msg.get("tool_calls")),
    )
    return LLMResponse(
        choices=[LLMChoice(message=msg, finish_reason=first.get("finish_reason"))],
        usage=_parse_usage(data.get("usage")),
        model=str(data.get("model") or fallback_model),
    )


def _should_retry_without_optional_params(resp: httpx.Response, payload: dict[str, Any]) -> dict[str, Any] | None:
    """兼容推理模型（如 o3/o4-mini）依次拒绝 max_tokens / temperature / reasoning_effort 的场景。"""
    if resp.status_code != 400:
        return None
    body_low = (resp.text or "").lower()
    retried = dict(payload)
    changed = False
    if "max_completion_tokens" in body_low and "max_tokens" in retried:
        retried["max_completion_tokens"] = retried.pop("max_tokens")
        changed = True
    if "temperature" in body_low and "temperature" in retried:
        retried.pop("temperature")
        changed = True
    if "reasoning_effort" in body_low and "reasoning_effort" in retried:
        retried.pop("reasoning_effort")
        changed = True
    return retried if changed else None


class OpenAICompatProtocol(BaseLLMProtocol):
    """标准 OpenAI Chat Completions 兼容协议适配器。"""

    protocol_name = "openai_compat"

    async def complete(
        self,
        client: httpx.AsyncClient,
        request: LLMCompletionRequest,
        *,
        retry_policy: LLMRetryPolicy | None = None,
    ) -> LLMResponse:
        endpoint = _build_chat_endpoint(request.api_base)
        headers = _build_headers(request.api_key, request.extra_headers)
        payload = _build_payload(request)
        req_timeout = build_http_timeout(request.timeout)
        compat_attempts = 0

        async def _attempt() -> LLMResponse:
            nonlocal payload, compat_attempts
            while True:
                try:
                    resp = await client.post(
                        endpoint, json=payload, headers=headers, timeout=req_timeout
                    )
                except HTTPX_REQUEST_ERRORS as exc:
                    raise map_httpx_error(exc, "OpenAI 兼容接口") from exc
                if compat_attempts < MAX_COMPAT_RETRIES:
                    retry_payload = _should_retry_without_optional_params(resp, payload)
                    if retry_payload is not None:
                        payload = retry_payload
                        compat_attempts += 1
                        continue
                raise_for_llm_status(resp, "OpenAI 兼容接口")
                data = parse_llm_json_object(resp, "OpenAI 兼容接口", result_keys=("choices",))
                return _parse_response(data, request.model)

        return await execute_with_llm_retry(
            _attempt,
            policy=retry_policy,
            protocol=self.protocol_name,
            model=request.model,
            operation_name="complete",
        )

    async def list_models(
        self,
        client: httpx.AsyncClient,
        api_base: str,
        api_key: str,
        timeout: float = 15.0,
        *,
        retry_policy: LLMRetryPolicy | None = None,
    ) -> list[RemoteModelInfo]:
        endpoint = _build_models_endpoint(api_base)
        headers = _build_headers(api_key)
        req_timeout = build_http_timeout(timeout)

        async def _attempt() -> Any:
            try:
                resp = await client.get(endpoint, headers=headers, timeout=req_timeout)
            except HTTPX_REQUEST_ERRORS as exc:
                raise map_httpx_error(exc, "拉取模型列表") from exc
            raise_for_llm_status(resp, "模型列表接口")
            return parse_llm_json(resp, "模型列表接口", result_keys=("data",))

        data = await execute_with_llm_retry(
            _attempt,
            policy=retry_policy,
            protocol=self.protocol_name,
            operation_name="list_models",
        )
        raw_list = data.get("data", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        models: list[RemoteModelInfo] = []
        seen: set[str] = set()
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            disp = str(item.get("name") or item.get("display_name") or "").strip()
            models.append(RemoteModelInfo(id=mid, display_name=disp))
        models.sort(key=lambda m: m.id.lower())
        return models
