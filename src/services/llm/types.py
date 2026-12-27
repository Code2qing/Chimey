"""原生多协议 LLM 客户端统一请求/响应数据结构与协议常量。"""

from dataclasses import dataclass, field
from typing import Any

from src.i18n import t

LLM_PROTOCOL_LABELS: dict[str, str] = {
    "openai_compat": "OpenAI 兼容",
    "anthropic": "Anthropic 原生",
    "gemini": "Google Gemini 原生",
}

SUPPORTED_LLM_PROTOCOLS: tuple[str, ...] = tuple(LLM_PROTOCOL_LABELS.keys())
DEFAULT_LLM_PROTOCOL = "openai_compat"
DEFAULT_LLM_TIMEOUT = 120.0
DEFAULT_LLM_CONNECT_TIMEOUT = 15.0


def normalize_llm_protocol(raw: str | None) -> str:
    """规范化协议名称，未知值回退为 openai_compat。"""
    cleaned = (raw or "").strip().lower()
    return cleaned if cleaned in LLM_PROTOCOL_LABELS else DEFAULT_LLM_PROTOCOL


def get_llm_protocol_label(protocol: str | None, locale: str | None = None) -> str:
    """返回本地化的 LLM 协议可读名称。"""
    cleaned = (protocol or "").strip().lower() or DEFAULT_LLM_PROTOCOL
    key = f"adm.llm.proto.{cleaned}"
    translated = t(key, locale)
    return translated if translated != key else LLM_PROTOCOL_LABELS.get(cleaned, cleaned)


@dataclass(slots=True)
class PromptTokensDetails:
    """兼容 OpenAI usage.prompt_tokens_details.cached_tokens 读取接口。"""

    cached_tokens: int = 0


@dataclass(slots=True)
class LLMUsage:
    """单次 LLM 调用的标准化 Token 用量。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0

    @property
    def prompt_tokens_details(self) -> PromptTokensDetails:
        return PromptTokensDetails(cached_tokens=self.cached_tokens)


@dataclass(slots=True)
class ToolCallFunction:
    """标准工具调用函数名与 JSON 字符串参数。"""

    name: str
    arguments: str


@dataclass(slots=True)
class LLMToolCall:
    """标准工具调用条目（保留可选 Gemini thought_signature 供多轮工具调用回传）。"""

    id: str
    function: ToolCallFunction
    type: str = "function"
    thought_signature: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "type": self.type,
            "function": {
                "name": self.function.name,
                "arguments": self.function.arguments,
            },
        }
        if self.thought_signature:
            payload["_thought_signature"] = self.thought_signature
        return payload


@dataclass(slots=True)
class LLMMessage:
    """标准助手响应消息（兼容 agent.py ReAct messages.append(msg.to_dict())，保留可选思考签名块）。"""

    role: str = "assistant"
    content: str | None = ""
    tool_calls: list[LLMToolCall] | None = None
    thinking_blocks: list[dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.tool_calls:
            payload["tool_calls"] = [tc.to_dict() for tc in self.tool_calls]
        if self.thinking_blocks:
            payload["_thinking_blocks"] = list(self.thinking_blocks)
        return payload


@dataclass(slots=True)
class LLMChoice:
    """标准响应候选条目。"""

    message: LLMMessage
    finish_reason: str | None = None


@dataclass(slots=True)
class LLMResponse:
    """统一的多协议 LLM 对话响应对象。"""

    choices: list[LLMChoice]
    usage: LLMUsage | None = None
    model: str = ""


@dataclass(frozen=True, slots=True)
class RemoteModelInfo:
    """从上游 /models 接口拉取的单个远端模型条目。"""

    id: str
    display_name: str = ""

    @property
    def effective_display_name(self) -> str:
        return self.display_name.strip() or self.id


@dataclass(slots=True)
class LLMCompletionRequest:
    """统一的多协议 LLM 对话补全请求对象。"""

    protocol: str
    model: str
    messages: list[dict[str, Any]]
    api_base: str
    api_key: str
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    reasoning_effort: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    timeout: float = DEFAULT_LLM_TIMEOUT
    max_retries: int | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)
