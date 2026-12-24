"""LLM Token 计费、积分换算、群时区零点计算与消息尾部格式化纯函数模块。"""

import re
from dataclasses import dataclass
from typing import Any

from src.i18n import t

GLOBAL_CONFIG_CHAT_ID = 0
DEFAULT_DAILY_CREDITS_LIMIT = 1000.0

_QUOTA_FOOTER_RE = re.compile(
    r"(?:\r?\n){1,2}(?:>\s*|<blockquote>)?⚡\s*"
    r"(?:"
    r"本次消耗\s*`?[^`\r\n]+`?\s*(?:积分|Credits)(?:[（(]\s*`?[^`\r\n)）]+`?\s*[Tt]okens?[)）])?\s*[｜|]\s*今日剩余\s*`?[^`\r\n]+`?"
    r"|"
    r"Cost\s*`?[^`\r\n]+`?\s*Credits(?:\s*\(\s*`?[^`\r\n)]+`?\s*[Tt]okens?\s*\))?\s*[｜|]\s*Remaining today\s*`?[^`\r\n]+`?"
    r")"
    r"(?:</blockquote>)?[ \t]*\Z"
)


@dataclass(frozen=True)
class ModelPricing:
    """单个模型的供应商标识与三档积分定价（单位：积分 / 百万 Tokens）"""

    provider_name: str = "default"
    model_key: str = "default"
    input_price_per_m: float = 0.0
    cached_input_price_per_m: float | None = None
    output_price_per_m: float = 0.0

    @property
    def effective_cached_price_per_m(self) -> float:
        if self.cached_input_price_per_m is not None:
            return self.cached_input_price_per_m
        return self.input_price_per_m


@dataclass
class LLMCallUsage:
    """单次或聚合 LLM 调用的 Token 明细与结算积分"""

    provider_name: str
    model_key: str
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    credits_cost: float = 0.0
    scene: str = "agent_chat"


def extract_token_usage(response: Any) -> tuple[int, int, int]:
    """从统一 LLMResponse 响应对象中安全提取 (prompt_tokens, cached_tokens, completion_tokens)"""
    usage = getattr(response, "usage", None)
    if not usage:
        return 0, 0, 0
    prompt = max(0, int(getattr(usage, "prompt_tokens", 0) or 0))
    comp = max(0, int(getattr(usage, "completion_tokens", 0) or 0))
    details = getattr(usage, "prompt_tokens_details", None)
    try:
        raw_cached = int(getattr(details, "cached_tokens", 0) or 0)
    except (TypeError, ValueError):
        raw_cached = 0
    cached = min(max(0, raw_cached), prompt)
    return prompt, cached, comp


def calculate_credits(
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    pricing: ModelPricing | None,
) -> float:
    """按三档单价计算单次调用消耗的积分（单位：积分 / 1,000,000 Tokens）"""
    if pricing is None:
        return 0.0
    safe_prompt = max(0, int(prompt_tokens or 0))
    safe_cached = min(max(0, int(cached_tokens or 0)), safe_prompt)
    uncached = safe_prompt - safe_cached
    safe_comp = max(0, int(completion_tokens or 0))
    cost = (
        uncached * pricing.input_price_per_m
        + safe_cached * pricing.effective_cached_price_per_m
        + safe_comp * pricing.output_price_per_m
    ) / 1_000_000.0
    return max(0.0, float(cost))


def calculate_tts_credits(input_bytes: int, price_per_m_bytes: float) -> float:
    """按合成文本 UTF-8 字节数与单价（Credits / 1M UTF-8 字节）折算 TTS 积分消耗。"""
    safe_bytes = max(0, int(input_bytes or 0))
    safe_price = max(0.0, float(price_per_m_bytes or 0.0))
    if safe_bytes == 0 or safe_price == 0.0:
        return 0.0
    return max(0.0, (safe_bytes * safe_price) / 1_000_000.0)


def build_call_usage(
    response: Any,
    pricing: ModelPricing | None,
    model_fallback: str = "unknown",
    scene: str = "agent_chat",
) -> LLMCallUsage:
    """从统一 LLMResponse 响应与定价构建单次调用的结算对象"""
    prompt, cached, comp = extract_token_usage(response)
    cost = calculate_credits(prompt, cached, comp, pricing)
    return LLMCallUsage(
        provider_name=pricing.provider_name if pricing else "default",
        model_key=pricing.model_key if pricing else model_fallback,
        prompt_tokens=prompt,
        cached_tokens=cached,
        completion_tokens=comp,
        credits_cost=cost,
        scene=scene,
    )


def format_credit_amount(val: float) -> str:
    """格式化积分消耗/余额：极小非零值保留最多 4 位有效小数，常规值保留 2 位小数"""
    safe_val = max(0.0, float(val or 0.0))
    if 0 < safe_val < 0.01:
        formatted = f"{safe_val:.4f}".rstrip("0").rstrip(".")
        return formatted if formatted != "0" else "0.0001"
    return f"{safe_val:.2f}"


def format_limit_amount(val: float) -> str:
    """格式化积分上限：整数去小数点，小数去末尾零"""
    safe_val = max(0.0, float(val or 0.0))
    if safe_val == int(safe_val):
        return str(int(safe_val))
    return f"{safe_val:.2f}".rstrip("0").rstrip(".")


def format_quota_footer(
    cost: float,
    remaining: float,
    daily_limit: float,
    total_tokens: int = 0,
    locale: str | None = None,
) -> str:
    """生成追加在群聊被动回复末尾的积分消耗、总 Token 数与剩余额度 Markdown 块"""
    cost_str = format_credit_amount(cost)
    rem_str = format_credit_amount(max(0.0, remaining))
    limit_str = format_limit_amount(daily_limit)
    tok_str = f"{max(0, int(total_tokens or 0)):,}"
    return t(
        "billing.quota_footer",
        locale,
        cost=cost_str,
        tokens=tok_str,
        remaining=rem_str,
        limit=limit_str,
    )


def append_quota_footer(
    text: str,
    cost: float,
    remaining: float,
    daily_limit: float,
    total_tokens: int = 0,
    locale: str | None = None,
) -> str:
    """在回复文本末尾追加积分与 Token 统计尾巴"""
    clean_body = (text or "").rstrip()
    return clean_body + format_quota_footer(
        cost, remaining, daily_limit, total_tokens=total_tokens, locale=locale
    )


def strip_quota_footer(text: str) -> str:
    """剥离末尾的积分统计尾巴（防御性保障入库历史记忆纯净）"""
    if not text:
        return ""
    return _QUOTA_FOOTER_RE.sub("", text).rstrip()
