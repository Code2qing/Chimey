import json
import logging
import re
from dataclasses import dataclass
from typing import Any

import litellm

from src.config import settings

logger = logging.getLogger("memoflow.proactive.scorer")

CANDIDATE_TRACK_EXPLANATIONS = {
    ("utility", "memory"): "群友在寻找/打听群聊过去的约定、推荐过的链接或历史事实",
    ("utility", "question"): "群友提出了明确的技术、现实或知识求助问题，且长久无人作答",
    ("banter", "flag"): "群友立下了明显的立誓 Flag（如发誓不熬夜、赌咒）或观点前后剧烈反转",
    ("banter", "assertion"): "群友发表了极端的真香预警断言（如“首发必冲”、“打死也不买”）",
    ("banter", "hot_velocity"): "群内多位群友正在高频热烈吹水，气氛活跃轻松",
}

PROACTIVE_DECISION_PROMPT = """你是一个 Telegram 群聊的智能交互决策中枢。你的任务是基于当前群聊上下文，客观评判 AI 是否应该【主动加入讨论】。

【群聊基本信息】
- 当前时间：{current_time} ({timezone})
- 群名称：{chat_title}
- 初筛触发特征：轨道={candidate_track}, 子类型={sub_type}
- 触发特征释义：{candidate_track_meaning}

【最近群聊上下文】
{recent_context}

{historical_hint_section}

【介入类型与门槛】
1. UTILITY (实用解答)：解答群友在过去提出的疑问或求助，或根据群聊记忆主动补充关键历史线索（如上次讨论定的时间、推荐的链接、遗忘的事项）。
2. BANTER (幽默补刀)：在热烈轻松或调侃氛围中，以一针见血的一句话（One-Liner，20~40字）进行幽默吐槽、立Flag打脸或群梗呼应。
3. NONE (保持沉默)：绝大多数情况下应保持沉默。

【红线守卫规则 - 触犯任何一条直接判定 NONE】
- ❌ 争吵对骂：群员间有指责、争论、对抗、攻击情绪时，坚决严禁介入！
- ❌ 严肃悲伤：话题涉及生病、裁员、失业、事故、分手、财产损失等严肃沉重议题，绝对禁止任何调侃或介入！
- ❌ 废话附和：严禁无营养的附和（如“哈哈确实”、“我也觉得”、“+1”）。
- ❌ 重复回答：若提问已经被其他群友解决或提问者已表示搞定，严禁重复作答！
- ❌ 缺乏事实：幽默发言必须精准、善意、对事不对人；严禁人身攻击。

【输出格式】
必须严格输出合法的 JSON 格式，包含以下字段，不包含任何 Markdown 代码块外的杂音：
{{
  "decision": "UTILITY" | "BANTER" | "NONE",
  "confidence": 0.0 到 1.0 之间的浮点数,
  "reason": "简明决策原因"
}}
"""


@dataclass
class ScorerDecision:
    decision: str  # "UTILITY" | "BANTER" | "NONE"
    confidence: float
    reason: str

    @property
    def should_intervene(self) -> bool:
        if self.decision == "UTILITY" and self.confidence >= 0.85:
            return True
        if self.decision == "BANTER" and self.confidence >= 0.90:
            return True
        return False


def _extract_json_from_llm(raw_text: str) -> dict[str, Any]:
    """防御性解析 LLM 返回的 JSON 字符串（处理带或不带 ```json 代码块的情况）"""
    text = raw_text.strip()
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if match:
        text = match.group(1).strip()
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]

    return json.loads(text)


class ProactiveScorer:
    """Stage 3: Fast LLM 决策与意愿打分器 (支持独立轻量小模型与思考程度配置)"""

    def __init__(
        self,
        model: str | None = None,
        api_base: str | None = None,
        api_key: str | None = None,
        reasoning_effort: str | None = None,
    ):
        target_model = model or settings.PROACTIVE_LLM_MODEL or settings.LLM_MODEL
        target_base = (
            api_base
            if api_base is not None
            else (settings.PROACTIVE_LLM_API_BASE or settings.LLM_API_BASE)
        )
        target_key = (
            api_key
            if api_key is not None
            else (settings.PROACTIVE_LLM_API_KEY or settings.LLM_API_KEY)
        )

        if "/" not in target_model:
            if target_base:
                target_model = f"openai/{target_model}"
            elif target_model.startswith("gemini"):
                target_model = f"gemini/{target_model}"
            elif target_model.startswith("claude"):
                target_model = f"anthropic/{target_model}"

        self.model = target_model
        self.api_base = target_base
        self.api_key = target_key
        self.reasoning_effort = (
            reasoning_effort
            if reasoning_effort is not None
            else settings.PROACTIVE_LLM_REASONING_EFFORT
        )

    async def evaluate(
        self,
        chat_title: str,
        timezone_str: str,
        current_time_str: str,
        recent_context: str,
        candidate_track: str,
        sub_type: str,
        historical_hint: str | None = None,
    ) -> ScorerDecision:
        """评估最近上下文并返回是否主动介入的决策对象"""
        hint_section = ""
        if historical_hint:
            hint_section = f"【历史记忆检索参考】\n{historical_hint}\n"

        meaning = CANDIDATE_TRACK_EXPLANATIONS.get(
            (candidate_track, sub_type),
            f"群聊特征分类: {candidate_track} - {sub_type}",
        )

        prompt = PROACTIVE_DECISION_PROMPT.format(
            current_time=current_time_str,
            timezone=timezone_str,
            chat_title=chat_title,
            candidate_track=candidate_track,
            sub_type=sub_type,
            candidate_track_meaning=meaning,
            recent_context=recent_context,
            historical_hint_section=hint_section,
        )

        messages = [
            {
                "role": "system",
                "content": "你是一个严格、克制、极高情商的群聊智能体决策器。你优先倾向于保持沉默，只在必要且极高价值的时刻建议介入。",
            },
            {"role": "user", "content": prompt},
        ]

        call_kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "api_base": self.api_base,
            "api_key": self.api_key or "sk-dummy",
            "temperature": 0.2,
            "max_tokens": 400,
        }
        if self.reasoning_effort:
            call_kwargs["reasoning_effort"] = self.reasoning_effort

        try:
            response = await litellm.acompletion(**call_kwargs)
            raw_content = response.choices[0].message.content or ""
            data = _extract_json_from_llm(raw_content)

            return ScorerDecision(
                decision=str(data.get("decision", "NONE")).upper(),
                confidence=float(data.get("confidence", 0.0)),
                reason=str(data.get("reason", "")),
            )
        except Exception as e:
            logger.error("Fast LLM 主动交互决策调用异常: %s", e)
            return ScorerDecision(
                decision="NONE",
                confidence=0.0,
                reason=f"LLM 调用异常: {e}",
            )
