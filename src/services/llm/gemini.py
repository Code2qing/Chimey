"""Google Gemini 原生 generateContent API 协议适配器（含多模态、工具调用与思考档位）。"""

import json
import uuid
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

_THINKING_BUDGETS = {"low": 1024, "medium": 4096, "high": 8192}
_HISTORY_USER_STUB = "（以下为群聊历史上下文）"


def _normalize_gemini_base(api_base: str) -> str:
    base = api_base.strip().rstrip("/")
    if "/models/" in base:
        base = base.split("/models/", 1)[0]
    if base.endswith("/v1beta") or base.endswith("/v1"):
        return base
    return f"{base}/v1beta"


def _strip_model_prefix(model: str) -> str:
    clean = model.strip()
    return clean[len("models/") :] if clean.startswith("models/") else clean


def _build_headers(api_key: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": (api_key or "").strip(),
    }
    if extra:
        headers.update(extra)
    return headers


def _convert_user_parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    if not isinstance(content, list):
        text = str(content or "")
        return [{"text": text}] if text else []
    parts: list[dict[str, Any]] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "text":
            text = str(item.get("text") or "")
            if text:
                parts.append({"text": text})
        elif item_type == "image_url":
            url = str((item.get("image_url") or {}).get("url") or "")
            parsed = parse_data_url(url)
            if parsed:
                mime, b64_data = parsed
                parts.append({"inlineData": {"mimeType": mime, "data": b64_data}})
    return parts


def _convert_assistant_parts(
    msg: dict[str, Any], call_id_to_name: dict[str, str]
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    text = extract_text_from_content(msg.get("content"))
    if text:
        parts.append({"text": text})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        fn_name = str(fn.get("name") or "")
        call_id = str(tc.get("id") or "")
        if call_id and fn_name:
            call_id_to_name[call_id] = fn_name
        raw_args = fn.get("arguments", "{}")
        try:
            args_obj = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
        except Exception:
            args_obj = {}
        part: dict[str, Any] = {
            "functionCall": {
                "name": fn_name,
                "args": args_obj if isinstance(args_obj, dict) else {},
            }
        }
        sig = tc.get("_thought_signature")
        if isinstance(sig, str) and sig:
            part["thoughtSignature"] = sig
        parts.append(part)
    return parts


def _append_content(contents: list[dict[str, Any]], role: str, parts: list[dict[str, Any]]) -> None:
    if not parts:
        return
    if contents and contents[-1]["role"] == role:
        contents[-1]["parts"].extend(parts)
    else:
        contents.append({"role": role, "parts": list(parts)})


def _convert_messages(messages: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    system_parts: list[dict[str, Any]] = []
    contents: list[dict[str, Any]] = []
    call_id_to_name: dict[str, str] = {}
    for msg in messages:
        role = str(msg.get("role") or "user")
        if role == "system":
            text = extract_text_from_content(msg.get("content")).strip()
            if text:
                system_parts.append({"text": text})
            continue
        if role == "tool":
            call_id = str(msg.get("tool_call_id") or "")
            fn_name = str(msg.get("name") or call_id_to_name.get(call_id) or "tool")
            part = {
                "functionResponse": {
                    "name": fn_name,
                    "response": {"result": extract_text_from_content(msg.get("content"))},
                }
            }
            _append_content(contents, "user", [part])
            continue
        if role == "assistant":
            _append_content(contents, "model", _convert_assistant_parts(msg, call_id_to_name))
            continue
        _append_content(contents, "user", _convert_user_parts(msg.get("content")))

    # Gemini generateContent 要求对话非空且首条为 user
    if not contents or contents[0]["role"] != "user":
        contents.insert(0, {"role": "user", "parts": [{"text": _HISTORY_USER_STUB}]})
    system_inst = {"parts": system_parts} if system_parts else None
    return system_inst, contents


def _clean_schema_for_gemini(schema: Any) -> Any:
    """移除 Gemini functionDeclarations 不支持的 JSON Schema 字段（如 additionalProperties）。"""
    if isinstance(schema, list):
        return [_clean_schema_for_gemini(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    cleaned: dict[str, Any] = {}
    for k, v in schema.items():
        if k in ("additionalProperties", "$schema", "default"):
            continue
        cleaned[k] = _clean_schema_for_gemini(v)
    return cleaned


def _convert_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not tools:
        return []
    decls: list[dict[str, Any]] = []
    for tool in tools:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        decl: dict[str, Any] = {
            "name": str(fn["name"]),
            "description": str(fn.get("description") or ""),
        }
        if fn.get("parameters"):
            decl["parameters"] = _clean_schema_for_gemini(fn["parameters"])
        decls.append(decl)
    return [{"functionDeclarations": decls}] if decls else []


def _build_payload(req: LLMCompletionRequest) -> dict[str, Any]:
    system_inst, contents = _convert_messages(req.messages)
    payload: dict[str, Any] = {"contents": contents}
    if system_inst:
        payload["systemInstruction"] = system_inst
    tools = _convert_tools(req.tools)
    if tools:
        payload["tools"] = tools
    gen_cfg: dict[str, Any] = {}
    if req.temperature is not None:
        gen_cfg["temperature"] = req.temperature
    budget = _THINKING_BUDGETS.get((req.reasoning_effort or "").lower())
    if budget is not None:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": budget}
    if req.max_tokens is not None:
        max_out = req.max_tokens
        # Gemini maxOutputTokens 包含思考 token，避免 thinkingBudget 耗尽打分/短输出额度
        if budget is not None and max_out <= budget:
            max_out = budget + max(req.max_tokens, 1024)
        gen_cfg["maxOutputTokens"] = max_out
    if gen_cfg:
        payload["generationConfig"] = gen_cfg
    return payload


def _parse_response(data: dict[str, Any], fallback_model: str) -> LLMResponse:
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise LLMResponseError(
            "Gemini 接口响应缺少有效的 candidates 字段",
            status_code=200,
            retryable=False,
        )
    first = candidates[0] if isinstance(candidates[0], dict) else {}
    parts = (first.get("content") or {}).get("parts") or []
    text_parts: list[str] = []
    tool_calls: list[LLMToolCall] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            continue
        if "text" in part and isinstance(part["text"], str):
            text_parts.append(part["text"])
        elif isinstance(part.get("functionCall"), dict):
            fc = part["functionCall"]
            args = fc.get("args") or {}
            sig = part.get("thoughtSignature")
            tool_calls.append(
                LLMToolCall(
                    id=f"gemini_call_{uuid.uuid4().hex[:8]}",
                    function=ToolCallFunction(
                        name=str(fc.get("name") or ""),
                        arguments=json.dumps(args, ensure_ascii=False),
                    ),
                    thought_signature=sig if isinstance(sig, str) and sig else None,
                )
            )

    raw_usage = data.get("usageMetadata")
    usage: LLMUsage | None = None
    if isinstance(raw_usage, dict):
        prompt = max(0, int(raw_usage.get("promptTokenCount") or 0))
        cached = max(0, int(raw_usage.get("cachedContentTokenCount") or 0))
        cand_tokens = max(0, int(raw_usage.get("candidatesTokenCount") or 0))
        thought_tokens = max(0, int(raw_usage.get("thoughtsTokenCount") or 0))
        usage = LLMUsage(
            prompt_tokens=prompt,
            completion_tokens=cand_tokens + thought_tokens,
            cached_tokens=min(cached, prompt),
        )

    msg = LLMMessage(
        role="assistant",
        content="".join(text_parts),
        tool_calls=tool_calls or None,
    )
    return LLMResponse(
        choices=[LLMChoice(message=msg, finish_reason=first.get("finishReason"))],
        usage=usage,
        model=str(data.get("modelVersion") or fallback_model),
    )


class GeminiProtocol(BaseLLMProtocol):
    """Google Gemini 原生 generateContent API 协议适配器。"""

    protocol_name = "gemini"

    async def complete(
        self,
        client: httpx.AsyncClient,
        request: LLMCompletionRequest,
        *,
        retry_policy: LLMRetryPolicy | None = None,
    ) -> LLMResponse:
        base = _normalize_gemini_base(request.api_base)
        model_id = _strip_model_prefix(request.model)
        endpoint = f"{base}/models/{model_id}:generateContent"
        headers = _build_headers(request.api_key, request.extra_headers)
        payload = _build_payload(request)
        req_timeout = build_http_timeout(request.timeout)

        async def _attempt() -> LLMResponse:
            try:
                resp = await client.post(endpoint, json=payload, headers=headers, timeout=req_timeout)
            except HTTPX_REQUEST_ERRORS as exc:
                raise map_httpx_error(exc, "Gemini 接口") from exc
            raise_for_llm_status(resp, "Gemini 接口")
            data = parse_llm_json_object(resp, "Gemini 接口", result_keys=("candidates",))
            return _parse_response(data, model_id)

        return await execute_with_llm_retry(
            _attempt,
            policy=retry_policy,
            protocol=self.protocol_name,
            model=model_id,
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
        endpoint = f"{_normalize_gemini_base(api_base)}/models"
        headers = _build_headers(api_key)
        req_timeout = build_http_timeout(timeout)

        async def _attempt() -> dict[str, Any]:
            try:
                resp = await client.get(
                    endpoint,
                    params={"pageSize": 1000},
                    headers=headers,
                    timeout=req_timeout,
                )
            except HTTPX_REQUEST_ERRORS as exc:
                raise map_httpx_error(exc, "Gemini 拉取模型列表") from exc
            raise_for_llm_status(resp, "Gemini 模型列表")
            return parse_llm_json_object(resp, "Gemini 模型列表", result_keys=("models",))

        data = await execute_with_llm_retry(
            _attempt,
            policy=retry_policy,
            protocol=self.protocol_name,
            operation_name="list_models",
        )
        raw_list = data.get("models", [])
        models: list[RemoteModelInfo] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            methods = item.get("supportedGenerationMethods") or []
            if methods and "generateContent" not in methods:
                continue
            mid = _strip_model_prefix(str(item.get("name") or ""))
            if not mid:
                continue
            disp = str(item.get("displayName") or "").strip()
            models.append(RemoteModelInfo(id=mid, display_name=disp))
        models.sort(key=lambda m: m.id.lower())
        return models
