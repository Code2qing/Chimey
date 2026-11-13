"""主动交互任务数据解析、资格校验与生成提示词构造辅助函数。"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from src.config import settings
from src.services.proactive.state import is_in_quiet_hours

logger = logging.getLogger("memoflow.proactive.worker")

BANTER_SYSTEM_INSTRUCTION = (
    "【当前场景特殊指令 - 高情商机智搭子模式】\n"
    "你现在正在以群内“高情商机智搭子与气氛组”的身份主动参与讨论。\n"
    "1. 核心目标：发表一句风趣幽默、分寸感极佳的趣味发言或根据场景直接参与复读（One-Liner，必须控制在 30~50 字以内，发完即走，轻松自然，绝不长篇大论）；\n"
    "2. 分寸与情商守则（极重要）：\n"
    "   - 善意幽默：调侃要像熟络朋友间会心一笑的逗趣，温和风趣，切忌尖酸刻薄、冷嘲热讽或阴阳怪气；\n"
    "   - 给足台阶：即使发现群友言行矛盾或立Flag，应以轻度打趣、巧妙提醒或捧哏为主，严禁居高临下“公开处刑”让人难堪；\n"
    "   - 拒绝刻薄与攻击：严禁人身攻击、粗口谩骂，严禁杠精挑刺，严禁无营养的附和（如‘哈哈确实’、‘+1’）；\n"
    "3. 工具赋能：你可以根据需要自主调用所有群记忆、检索与统计工具寻找趣味素材（如立誓名场面、历史言论趣味对照）；如果你认为当前上下文已经足够精彩，也可以直接针对现场气氛即兴接梗，无需调用工具。"
)
UTILITY_BUFFER_PREFIXES = ("路过", "看大家", "冒个泡", "翻了下")


@dataclass(slots=True)
class ProactiveTaskMeta:
    """主动交互任务标量元数据。"""

    chat_id: int
    message_id: int
    user_id: int
    speaker: str
    text: str
    track: str
    sub_type: str
    reply_to_parent_id: int | None
    trigger_dt: datetime

    @property
    def is_hot_velocity(self) -> bool:
        return self.track == "banter" and self.sub_type == "hot_velocity"


@dataclass(slots=True)
class PreparedChatConfig:
    """短读会话中提取的不可变群配置快照，不持有 ORM 实例。"""

    chat_title: str
    timezone_str: str
    custom_system_prompt: str | None
    cooldown_sec: int
    min_msg_gap: int
    max_daily_banter: int
    chat_bot_id: int | None


def parse_task_meta(task: dict[str, Any]) -> ProactiveTaskMeta:
    """解析 Redis 队列任务字典为强类型标量。"""
    trigger_ts = float(task.get("trigger_time", 0.0))
    return ProactiveTaskMeta(
        chat_id=int(task["chat_id"]),
        message_id=int(task["message_id"]),
        user_id=int(task.get("user_id", 0)),
        speaker=task.get("speaker", "群友"),
        text=task.get("text", ""),
        track=task.get("track", "utility"),
        sub_type=task.get("sub_type", "question"),
        reply_to_parent_id=task.get("reply_to_parent_id"),
        trigger_dt=datetime.fromtimestamp(trigger_ts, tz=UTC),
    )


def _find_ineligible_reason(chat: Any, parsed: ProactiveTaskMeta) -> str | None:
    """检查群组配置是否不满足主动介入前置条件，返回跳过日志文案。"""
    if not chat:
        return "记录不存在"
    if not chat.is_active:
        return "未激活 (is_active=False)"
    if not chat.proactive_enabled:
        return "未开启主动讨论 (proactive_enabled=False)"
    if chat.proactive_mode == "utility_only" and parsed.track != "utility":
        return f"处于 utility_only 模式，跳过 {parsed.track}"
    if chat.proactive_mode == "banter_only" and parsed.track != "banter":
        return f"处于 banter_only 模式，跳过 {parsed.track}"
    if is_in_quiet_hours(chat.proactive_quiet_hours, chat.timezone):
        return f"处于免打扰静默时段 ({chat.proactive_quiet_hours}, {chat.timezone})"
    return None


def build_chat_config_if_eligible(
    chat: Any, parsed: ProactiveTaskMeta
) -> PreparedChatConfig | None:
    """校验群激活状态、主动开关、轨道模式与免打扰时段，并返回标量配置。"""
    reason = _find_ineligible_reason(chat, parsed)
    if reason is not None:
        logger.info("群组 %s 跳过主动交互任务 (message_id=%s): %s", parsed.chat_id, parsed.message_id, reason)
        return None
    cooldown_sec = (
        chat.proactive_cooldown_utility if parsed.track == "utility" else chat.proactive_cooldown_banter
    )
    raw_gap = getattr(chat, "proactive_min_message_gap", None)
    raw_banter = getattr(chat, "proactive_max_daily_banter", None)
    return PreparedChatConfig(
        chat_title=chat.title,
        timezone_str=chat.timezone,
        custom_system_prompt=chat.system_prompt,
        cooldown_sec=cooldown_sec,
        min_msg_gap=raw_gap if raw_gap is not None else settings.PROACTIVE_DEFAULT_MIN_MESSAGE_GAP,
        max_daily_banter=raw_banter if raw_banter is not None else settings.PROACTIVE_DEFAULT_MAX_DAILY_BANTER,
        chat_bot_id=getattr(chat, "bot_id", None),
    )


async def persist_proactive_usage(
    llm_repo: Any,
    session_factory: Any,
    chat_id: int,
    user_id: int | None,
    message_id: int | None,
    scene: str,
    records: list[Any],
) -> None:
    """在独立写事务中持久化主动交互 Token 流水。"""
    async with session_factory.begin() as session:
        for rec in records:
            await llm_repo.record_usage(
                session=session,
                chat_id=chat_id,
                user_id=user_id,
                message_id=message_id,
                scene=scene,
                counts_toward_quota=False,
                provider_name=rec.provider_name,
                model_key=rec.model_key,
                prompt_tokens=rec.prompt_tokens,
                cached_tokens=rec.cached_tokens,
                completion_tokens=rec.completion_tokens,
                credits_cost=rec.credits_cost,
            )


async def check_already_answered_in_db(
    session: Any,
    chat_id: int,
    target_message_id: int,
    trigger_user_id: int,
) -> bool:
    """Stage 2 DB 查询：检查是否有真人回复或提问者本人表示已解决。"""
    from sqlalchemy import select

    from src.db.models import Message

    stmt = select(Message).where(
        Message.chat_id == chat_id,
        Message.reply_to_message_id == target_message_id,
        Message.message_id > target_message_id,
        Message.is_bot.is_(False),
        Message.is_self.is_(False),
    )
    if (await session.execute(stmt)).scalars().first():
        logger.info("群组 %s 消息 %s 已被真人回复，取消主动介入", chat_id, target_message_id)
        return True
    followup_stmt = (
        select(Message.text)
        .where(
            Message.chat_id == chat_id,
            Message.user_id == trigger_user_id,
            Message.message_id > target_message_id,
        )
        .limit(100)
    )
    solved_keywords = ("解决了", "搞定了", "弄好了", "没事了", "懂了", "好了好了", "谢谢大家")
    for (f_text,) in (await session.execute(followup_stmt)).all():
        if any(kw in f_text for kw in solved_keywords):
            logger.info("群组 %s 提问者已解决问题，取消主动介入", chat_id)
            return True
    return False


def _build_banter_user_prompt(
    speaker: str, text: str, sub_type: str, target_reply_id: int | None
) -> str:
    """按触发子类型生成幽默搭子模式的用户提示词。"""
    if sub_type in ("flag", "assertion"):
        return (
            f'【系统触发】群友【{speaker}】刚刚发言："{text}"。\n'
            "请自主评估是否需要调用工具查阅该群友的历史记录或立誓线索作为趣味素材，最后输出一句 30~50 字以内、分寸感极好、善意风趣的高情商调侃。"
        )
    if sub_type == "hot_velocity" and target_reply_id:
        return (
            f"【系统触发】群内多位群友正在高频热烈交流，决策评估决定回复消息 [message_id: {target_reply_id}]。\n"
            "请结合当前群聊气氛与整体上下文，自主决定是否检索记忆，插一句 30~50 字以内、幽默风趣且高情商的机智接梗/善意调侃。"
        )
    if sub_type == "hot_velocity":
        return (
            "【系统触发】群内多位群友正在高频热烈交流，决策评估决定直接在群内发言（不回复特定单条消息）。\n"
            "请结合当前群聊气氛与整体上下文，自主决定是否检索记忆，直接插一句 30~50 字以内、幽默风趣且高情商的机智接梗/气氛总结。"
        )
    return (
        f'【系统触发】群内多位群友正在高频热烈交流（触发发言来自【{speaker}】："{text}"）。\n'
        "请结合当前群聊气氛与话题，自主决定是否检索记忆，直接插一句 30~50 字以内、幽默风趣且高情商的机智接梗/气氛总结。"
    )


def build_proactive_generation_prompts(
    decision_type: str,
    base_prompt: str | None,
    speaker: str,
    text: str,
    sub_type: str,
    target_reply_id: int | None,
) -> tuple[str | None, str] | None:
    """根据决策模式构造 `(custom_system_prompt, user_prompt)`。"""
    if decision_type == "UTILITY":
        return base_prompt, f"请针对群友【{speaker}】的提问或讨论简明扼要地解答：{text}"
    if decision_type == "BANTER":
        sys_prompt = f"{base_prompt or ''}\n\n{BANTER_SYSTEM_INSTRUCTION}".strip()
        user_prompt = _build_banter_user_prompt(speaker, text, sub_type, target_reply_id)
        return sys_prompt, user_prompt
    return None


def format_utility_reply(reply_content: str) -> str:
    """为实用解答补充礼貌缓冲前缀，同时保留 AgentChatResponse 属性。"""
    if not reply_content or any(reply_content.startswith(p) for p in UTILITY_BUFFER_PREFIXES):
        return reply_content
    prefixed = f"路过补充一下：\n{reply_content}"
    if hasattr(reply_content, "usage_records"):
        return reply_content.__class__(
            prefixed,
            total_credits=getattr(reply_content, "total_credits", 0.0),
            prompt_tokens=getattr(reply_content, "prompt_tokens", 0),
            cached_tokens=getattr(reply_content, "cached_tokens", 0),
            completion_tokens=getattr(reply_content, "completion_tokens", 0),
            usage_records=list(getattr(reply_content, "usage_records", []) or []),
        )
    return prefixed


def build_agent_service_for_cfg(
    base: Any, custom_agent: bool, cfg: Any
) -> Any:
    """按已解析的群 LLM 配置返回 AgentService（默认每轮按需新建实例）。"""
    from src.services.agent import AgentService

    if cfg is None:
        return base if custom_agent else AgentService()
    if custom_agent and not cfg.is_custom:
        return base
    kwargs: dict[str, Any] = {
        "model": cfg.model,
        "api_key": cfg.api_key,
        "api_base": cfg.api_base,
        "reasoning_effort": cfg.reasoning_effort,
        "vision_service": cfg.vision.service if cfg.vision else (base.vision_service if base else None),
        "vision_mode": cfg.vision.mode if cfg.vision else None,
        "supports_vision": cfg.supports_vision,
        "pricing": cfg.pricing,
    }
    if base is not None:
        kwargs.update(
            max_iterations=base.max_iterations,
            search_service=base.search_service,
            enable_web_search=base.enable_web_search,
            web_search_service=base.web_search_service,
        )
    return AgentService(**kwargs)


def build_scorer_kwargs(
    parsed: ProactiveTaskMeta,
    cfg: PreparedChatConfig,
    recent_context_msgs: list[dict[str, str]],
    now_local: str,
) -> dict[str, Any]:
    """构建 Stage 3 打分器调用参数字典。"""
    is_hot = parsed.is_hot_velocity
    return {
        "chat_title": cfg.chat_title,
        "timezone_str": cfg.timezone_str,
        "current_time_str": now_local,
        "recent_context": "\n".join(m["content"] for m in recent_context_msgs),
        "candidate_track": parsed.track,
        "sub_type": parsed.sub_type,
        "target_speaker": None if is_hot else parsed.speaker,
        "target_text": None if is_hot else parsed.text,
        "target_message_id": None if is_hot else parsed.message_id,
    }


def build_scorer_for_cfg(
    default_scorer: Any, custom_scorer: bool, cfg: Any
) -> Any:
    """按已解析的群 LLM 配置返回打分器。"""
    from src.services.proactive.scorer import ProactiveScorer

    if cfg is None or (custom_scorer and not cfg.scorer.is_custom):
        return default_scorer
    s = cfg.scorer
    return ProactiveScorer(
        model=s.model, api_base=s.api_base, api_key=s.api_key,
        reasoning_effort=s.reasoning_effort, pricing=s.pricing,
    )
