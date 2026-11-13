"""Agent 响应模型、用量累加器、文本清理与模型前缀规范化辅助模块。"""

import re
from dataclasses import dataclass, field
from typing import Any

from src.services.billing import LLMCallUsage


class AgentChatResponse(str):
    """继承自 str 的 Agent 响应对象：完全兼容 str 操作，同时携带本次问答全链路 Token 与积分账单"""

    total_credits: float
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    usage_records: list[LLMCallUsage]

    def __new__(
        cls,
        content: str,
        total_credits: float = 0.0,
        prompt_tokens: int = 0,
        cached_tokens: int = 0,
        completion_tokens: int = 0,
        usage_records: list[LLMCallUsage] | None = None,
    ):
        obj = super().__new__(cls, content)
        obj.total_credits = float(total_credits or 0.0)
        obj.prompt_tokens = int(prompt_tokens or 0)
        obj.cached_tokens = int(cached_tokens or 0)
        obj.completion_tokens = int(completion_tokens or 0)
        obj.usage_records = list(usage_records or [])
        return obj

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class _UsageAccumulator:
    """累加单次问答多轮 LLM/Vision 调用的 Token 与积分账单"""

    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    credits: float = 0.0
    records: list[LLMCallUsage] = field(default_factory=list)

    def add(self, usage: LLMCallUsage) -> None:
        self.records.append(usage)
        self.prompt_tokens += usage.prompt_tokens
        self.cached_tokens += usage.cached_tokens
        self.completion_tokens += usage.completion_tokens
        self.credits += usage.credits_cost

    def to_response(self, content: str) -> AgentChatResponse:
        return AgentChatResponse(
            content,
            total_credits=self.credits,
            prompt_tokens=self.prompt_tokens,
            cached_tokens=self.cached_tokens,
            completion_tokens=self.completion_tokens,
            usage_records=self.records,
        )


def normalize_agent_model_name(model: str, api_base: str) -> str:
    """为未显式带 provider 前缀的模型名称自动补全 litellm 路由前缀。"""
    if "/" in model:
        return model
    if api_base:
        return f"openai/{model}"
    if model.startswith("gemini"):
        return f"gemini/{model}"
    if model.startswith("claude"):
        return f"anthropic/{model}"
    return model


def clean_bot_response(content: str | None) -> str:
    """防御性清理：剔除个别模型因少样本模仿而误加的 [时间戳] 昵称 (本助手): 前缀"""
    if not content:
        return ""
    text = re.sub(
        r"^\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?\]\s*(?:.*?(?:\(本助手\))?\s*[:：]\s*)?",
        "",
        content.strip(),
    )
    return text.strip()


def get_cached_tokens(response: Any) -> int:
    """读取 prompt 缓存命中 token 数"""
    try:
        usage = getattr(response, "usage", None)
        details = getattr(usage, "prompt_tokens_details", None)
        return int(getattr(details, "cached_tokens", 0) or 0)
    except Exception:
        return 0


def extract_partial_usage_records(exc: Exception, agt_svc: Any = None) -> list[LLMCallUsage]:
    """优先从异常附带的部分用量账单中提取流水，兼容旧桩对象的 last_response。"""
    partial = getattr(exc, "partial_usage_records", None)
    if partial:
        return list(partial)
    partial_resp = getattr(agt_svc, "last_response", None) if agt_svc is not None else None
    return list(getattr(partial_resp, "usage_records", None) or [])
