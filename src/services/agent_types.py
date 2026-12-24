"""Agent 响应模型、用量累加器、日志收尾与文本清理辅助模块。"""

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from src.services.billing import LLMCallUsage, build_call_usage
from src.services.llm_types import ResolvedLLMConfig, normalize_model_name
from src.utils import format_duration

logger = logging.getLogger("chimey.agent")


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

    def attach_partial_usage(self, exc: Exception) -> None:
        """将中断前已产生的 LLM/Vision 用量账单挂载至异常对象，避免可变实例状态并发串扰。"""
        if self.records and not hasattr(exc, "partial_usage_records"):
            exc.partial_usage_records = list(self.records)  # type: ignore[attr-defined]

    def record_completion(
        self,
        response: Any,
        llm_config: ResolvedLLMConfig,
        chat_id: int,
        label: str,
    ) -> None:
        """从单轮 completion 响应中抽取并累计 Token 与积分消耗。"""
        if not (hasattr(response, "usage") and response.usage):
            return
        norm_model = normalize_model_name(llm_config.model, llm_config.api_base)
        usage = build_call_usage(
            response, llm_config.pricing, model_fallback=norm_model, scene="agent_chat"
        )
        self.add(usage)
        logger.info(
            "🧠 [LLM Call] Chat: %s | %s | prompt=%d (cached=%d) completion=%d | credits=%.4f",
            chat_id,
            label,
            usage.prompt_tokens,
            usage.cached_tokens,
            usage.completion_tokens,
            usage.credits_cost,
        )

    def to_response(self, content: str) -> AgentChatResponse:
        return AgentChatResponse(
            content,
            total_credits=self.credits,
            prompt_tokens=self.prompt_tokens,
            cached_tokens=self.cached_tokens,
            completion_tokens=self.completion_tokens,
            usage_records=self.records,
        )

    def finalize_response(
        self,
        prefix: str,
        chat_id: int,
        chat_title: str,
        rounds_executed: int,
        max_iterations: int,
        start_time: float,
        total_llm_time: float,
        total_tool_time: float,
        tools_invoked: list[str],
        content: str | None,
        empty_fallback: str,
        finish_reason: Any = None,
    ) -> AgentChatResponse:
        """记录 ReAct 完成日志并规范化最终回复文本。"""
        total_tokens = self.prompt_tokens + self.completion_tokens
        finish_suffix = f" | Finish reason: {finish_reason}" if finish_reason is not None else ""
        logger.info(
            f'🎯 [{prefix}] Chat: %s ("%s") | Rounds: %d/%d | Time: %s (LLM: %s, Tools: %s) | '
            "Tools called: %s | Tokens: %d (prompt=%d, cached=%d, completion=%d) | Credits: %.4f"
            f"{finish_suffix}",
            chat_id,
            chat_title,
            rounds_executed,
            max_iterations,
            format_duration(time.perf_counter() - start_time),
            format_duration(total_llm_time),
            format_duration(total_tool_time),
            tools_invoked or "None",
            total_tokens,
            self.prompt_tokens,
            self.cached_tokens,
            self.completion_tokens,
            self.credits,
        )
        cleaned = clean_bot_response(content)
        if not cleaned and finish_reason is not None:
            logger.warning("⚠️ [Empty Response] Chat: %s | Finish reason: %s", chat_id, finish_reason)
        return self.to_response(cleaned or empty_fallback)


def clean_bot_response(content: str | None) -> str:
    """防御性清理：剔除个别模型因少样本模仿而误加的 [时间戳] 昵称 (本助手)/(assistant): 前缀"""
    if not content:
        return ""
    text = re.sub(
        r"^\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?\]\s*(?:.*?(?:\((?:本助手|assistant)\))?\s*[:：]\s*)?",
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


def extract_partial_usage_records(exc: Exception) -> list[LLMCallUsage]:
    """从异常附带的部分用量账单中提取已产生的调用流水。"""
    partial = getattr(exc, "partial_usage_records", None)
    return list(partial) if partial else []
