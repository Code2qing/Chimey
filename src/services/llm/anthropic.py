"""Anthropic 原生 Messages API 协议适配器（含 Prompt Cache、Tool Use、Vision 与带签名 Thinking）。"""

import json
from typing import Any

import httpx

from src.services.llm.base import (
    BaseLLMProtocol,
    build_http_timeout,
    extract_text_from_content,
    parse_data_url,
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

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_ANTHROPIC_MAX_TOKENS = 4096
_THINKING_BUDGETS = {"low": 2048, "medium": 8192, "high": 16384}
_HISTORY_USER_STUB = "（以下为群聊历史上下文）"


def _normalize_v1_base(api_base: str) -> str:
    base = api_base.strip().rstrip("/")
    if base.endswith("/messages"):
        return base[: -len("/messages")]
    if base.endswith("/v1"):
        return base
    return f"{base}/v1"


def _build_headers(api_key: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "anthropic-version": ANTHROPIC_VERSION,
        "x-api-key": (api_key or "").strip(),
    }
    if extra:
        headers.update(extra)
    return headers


def _convert_user_content(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        text = str(content or "")
        return [{"type": "text", "text": text}] if text else []
    blocks: list[dict[str, Any]] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "text":
            text = str(item.get("text") or "")
            if text:
                blocks.append({"type": "text", "text": text})
        elif item_type == "image_url":
            url = str((item.get("image_url") or {}).get("url") or "")
            parsed = parse_data_url(url)
            if parsed:
                mime, b64_data = parsed
                blocks.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": mime, "data": b64_data},
                    }
                )
            elif url.startswith(("http://", "https://")):
                blocks.append({"type": "image", "source": {"type": "url", "url": url}})
    return blocks


def _convert_assistant_blocks(msg: dict[str, Any]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    # 思考模型多轮工具调用必须将原始带签名 thinking / redacted_thinking 块置于最前
    for tb in msg.get("_thinking_blocks") or []:
        if isinstance(tb, dict) and tb.get("type") in ("thinking", "redacted_thinking"):
            blocks.append(dict(tb))
    text = extract_text_from_content(msg.get("content"))
    if text:
        blocks.append({"type": "text", "text": text})
    for idx, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments", "{}")
        try:
            args_obj = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except Exception:
            args_obj = {}
        blocks.append(
            {
                "type": "tool_use",
                "id": str(tc.get("id") or f"toolu_{idx}"),
                "name": str(fn.get("name") or ""),
                "input": args_obj if isinstance(args_obj, dict) else {},
            }
        )
    return blocks


def _append_or_merge_role(
    converted: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]
) -> None:
    if not blocks:
        return
    if converted and converted[-1]["role"] == role:
        converted[-1]["content"].extend(blocks)
    else:
        converted.append({"role": role, "content": list(blocks)})


def _convert_messages(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    system_blocks: list[dict[str, Any]] = []
    converted: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role") or "user")
        if role == "system":
            text = extract_text_from_content(msg.get("content")).strip()
            if text:
                system_blocks.append({"type": "text", "text": text})
            continue
        if role == "tool":
            tool_text = extract_text_from_content(msg.get("content")) or "(empty)"
            block = {
                "type": "tool_result",
                "tool_use_id": str(msg.get("tool_call_id") or ""),
                "content": tool_text,
            }
            _append_or_merge_role(converted, "user", [block])
            continue
        if role == "assistant":
            _append_or_merge_role(converted, "assistant", _convert_assistant_blocks(msg))
            continue
        _append_or_merge_role(converted, "user", _convert_user_content(msg.get("content")))

    # Anthropic Messages API 强制要求非空且首条为 user
    if not converted or converted[0]["role"] != "user":
        converted.insert(0, {"role": "user", "content": [{"type": "text", "text": _HISTORY_USER_STUB}]})
    if system_blocks:
        system_blocks[-1]["cache_control"] = {"type": "ephemeral"}
    return system_blocks, converted


def _convert_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not tools:
        return []
    out: list[dict[str, Any]] = []
    for tool in tools:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        out.append(
            {
                "name": str(fn["name"]),
                "description": str(fn.get("description") or ""),
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return out


def _build_payload(req: LLMCompletionRequest) -> dict[str, Any]:
    system_blocks, messages = _convert_messages(req.messages)
    max_tokens = req.max_tokens or DEFAULT_ANTHROPIC_MAX_TOKENS
    payload: dict[str, Any] = {
        "model": req.model.strip(),
        "messages": messages,
        "max_tokens": max_tokens,
    }
    if system_blocks:
        payload["system"] = system_blocks
    tools = _convert_tools(req.tools)
    if tools:
        payload["tools"] = tools
    budget = _THINKING_BUDGETS.get((req.reasoning_effort or "").lower())
    if budget:
        payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        if payload["max_tokens"] <= budget:
            payload["max_tokens"] = budget + DEFAULT_ANTHROPIC_MAX_TOKENS
    elif req.temperature is not None:
        payload["temperature"] = req.temperature
    return payload


def _parse_response(data: dict[str, Any], fallback_model: str) -> LLMResponse:
    raw_content = data.get("content")
    if not isinstance(raw_content, list):
        raise LLMResponseError(
            "Anthropic 接口响应缺少有效的 content 字段",
            status_code=200,
            retryable=False,
        )
    text_parts: list[str] = []
    tool_calls: list[LLMToolCall] = []
    thinking_blocks: list[dict[str, Any]] = []
    for block in raw_content:
        if not isinstance(block, dict):
            continue
        b_type = block.get("type")
        if b_type in ("thinking", "redacted_thinking"):
            thinking_blocks.append(dict(block))
        elif b_type == "text":
            text_parts.append(str(block.get("text") or ""))
        elif b_type == "tool_use":
            args = block.get("input") or {}
            tool_calls.append(
                LLMToolCall(
                    id=str(block.get("id") or f"toolu_{len(tool_calls)}"),
                    function=ToolCallFunction(
                        name=str(block.get("name") or ""),
                        arguments=json.dumps(args, ensure_ascii=False),
                    ),
                )
            )

    raw_usage = data.get("usage")
    usage: LLMUsage | None = None
    if isinstance(raw_usage, dict):
        inp = int(raw_usage.get("input_tokens") or 0)
        cache_create = int(raw_usage.get("cache_creation_input_tokens") or 0)
        cache_read = int(raw_usage.get("cache_read_input_tokens") or 0)
        total_prompt = max(0, inp + cache_create + cache_read)
        out_tokens = max(0, int(raw_usage.get("output_tokens") or 0))
        usage = LLMUsage(
            prompt_tokens=total_prompt,
            completion_tokens=out_tokens,
            cached_tokens=min(max(0, cache_read), total_prompt),
        )

    msg = LLMMessage(
        role="assistant",
        content="".join(text_parts),
        tool_calls=tool_calls or None,
        thinking_blocks=thinking_blocks or None,
    )
    return LLMResponse(
        choices=[LLMChoice(message=msg, finish_reason=data.get("stop_reason"))],
        usage=usage,
        model=str(data.get("model") or fallback_model),
    )


class AnthropicProtocol(BaseLLMProtocol):
    """Anthropic 原生 Messages API 协议适配器。"""

    protocol_name = "anthropic"

    async def complete(
        self,
        client: httpx.AsyncClient,
        request: LLMCompletionRequest,
        *,
        retry_policy: LLMRetryPolicy | None = None,
    ) -> LLMResponse:
        endpoint = f"{_normalize_v1_base(request.api_base)}/messages"
        headers = _build_headers(request.api_key, request.extra_headers)
        payload = _build_payload(request)
        req_timeout = build_http_timeout(request.timeout)

        async def _attempt() -> LLMResponse:
            try:
                resp = await client.post(endpoint, json=payload, headers=headers, timeout=req_timeout)
            except HTTPX_REQUEST_ERRORS as exc:
                raise map_httpx_error(exc, "Anthropic 接口") from exc
            raise_for_llm_status(resp, "Anthropic 接口")
            data = parse_llm_json_object(resp, "Anthropic 接口", result_keys=("content",))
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
        endpoint = f"{_normalize_v1_base(api_base)}/models"
        headers = _build_headers(api_key)
        req_timeout = build_http_timeout(timeout)

        async def _attempt() -> dict[str, Any]:
            try:
                resp = await client.get(endpoint, headers=headers, timeout=req_timeout)
            except HTTPX_REQUEST_ERRORS as exc:
                raise map_httpx_error(exc, "Anthropic 拉取模型列表") from exc
            raise_for_llm_status(resp, "Anthropic 模型列表")
            return parse_llm_json_object(resp, "Anthropic 模型列表", result_keys=("data",))

        data = await execute_with_llm_retry(
            _attempt,
            policy=retry_policy,
            protocol=self.protocol_name,
            operation_name="list_models",
        )
        raw_list = data.get("data", [])
        models = [
            RemoteModelInfo(
                id=str(item.get("id") or "").strip(),
                display_name=str(item.get("display_name") or "").strip(),
            )
            for item in raw_list
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        ]
        models.sort(key=lambda m: m.id.lower())
        return models
