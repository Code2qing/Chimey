"""主动交互任务数据解析、资格校验与生成提示词构造辅助函数。"""

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from src.config import settings
from src.services.persona import resolve_effective_system_prompt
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
    "3. 工具赋能与目标聚焦：你可以根据需要自主调用所有群记忆、检索与统计工具寻找趣味素材（如立誓名场面、历史言论趣味对照）；"
    "若用户指令已指定回复某条具体消息，务必以该条消息为核心展开，切勿答非所问；若未指定单条消息且无需查工具，也可以直接针对现场气氛即兴接梗。"
)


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
    stage1_source: str | None = None
    stage1_prob: float | None = None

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
    raw_prob = task.get("stage1_prob")
    try:
        stage1_prob = float(raw_prob) if raw_prob is not None else None
    except (TypeError, ValueError):
        stage1_prob = None
    return ProactiveTaskMeta(
        chat_id=int(task["chat_id"]),
        message_id=int(task["message_id"]),
        user_id=int(task.get("user_id", 0)),
        speaker=task.get("speaker", "群友"),
        text=task.get("text", ""),
        track=task.get("track", "utility"),
        sub_type=task.get("sub_type", "utility"),
        reply_to_parent_id=task.get("reply_to_parent_id"),
        trigger_dt=datetime.fromtimestamp(trigger_ts, tz=UTC),
        stage1_source=task.get("stage1_source"),
        stage1_prob=stage1_prob,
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
        custom_system_prompt=resolve_effective_system_prompt(chat),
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


_CONTEXT_LINE_RE = re.compile(
    r"^\[message_id:\s*(\d+)\]"
    r"(?:\s*\[reply_to:\s*(\d+)\])?"
    r"(?:\s*\[\d{4}-\d{2}-\d{2}[^\]]*\])?"
    r"\s*(?:"
    r"([^\n]+?\s+(?:\(本助手\)|\[外部Bot\]))(?::\s+(.*)|:\s*$)"
    r"|"
    r"([^\n]+?)(?::\s+(.*)|:\s*$)"
    r")",
    re.DOTALL,
)
_UNTRUSTED_TAG_RE = re.compile(r"<(/?untrusted_chat_history)>", re.IGNORECASE)


@dataclass(slots=True)
class ContextMessageItem:
    """从工作记忆上下文行解析出的结构化消息条目。"""

    message_id: int
    reply_to_message_id: int | None
    speaker: str
    text: str
    role: str
    is_bot: bool = False
    is_self: bool = False


@dataclass(slots=True)
class ProactiveTargetResolution:
    """Stage 3 -> Stage 4 解析并校验后的最终回复目标。"""

    reply_to_message_id: int | None
    target_speaker: str | None
    target_text: str | None
    parent_message_id: int | None


def _parse_speaker_and_bot_flag(raw_speaker: str, role: str) -> tuple[str, bool, bool]:
    speaker = raw_speaker.strip()
    is_self = role == "assistant"
    is_bot = is_self
    if speaker.endswith(" (本助手)"):
        speaker = speaker[: -len(" (本助手)")].strip()
        is_self = True
        is_bot = True
    elif speaker.endswith(" [外部Bot]"):
        speaker = speaker[: -len(" [外部Bot]")].strip()
        is_bot = True
    return (speaker or "群友"), is_bot, is_self


def parse_working_memory_index(
    recent_context_msgs: list[dict[str, str]],
) -> dict[int, ContextMessageItem]:
    """将工作记忆消息列表解析为以 message_id 为键的索引表。"""
    index: dict[int, ContextMessageItem] = {}
    for msg in recent_context_msgs:
        content = msg.get("content") or ""
        m = _CONTEXT_LINE_RE.match(content.strip())
        if not m:
            continue
        msg_id = int(m.group(1))
        reply_id = int(m.group(2)) if m.group(2) else None
        role = msg.get("role", "user")
        raw_speaker = m.group(3) if m.group(3) is not None else m.group(5)
        raw_text = m.group(4) if m.group(3) is not None else m.group(6)
        speaker, is_bot, is_self = _parse_speaker_and_bot_flag(raw_speaker or "", role)
        text = (raw_text or "").strip()
        index[msg_id] = ContextMessageItem(
            message_id=msg_id,
            reply_to_message_id=reply_id,
            speaker=speaker,
            text=text,
            role=role,
            is_bot=is_bot,
            is_self=is_self,
        )
    return index


def build_working_memory_index(
    recent_context_msgs: list[dict[str, str]],
) -> dict[int, ContextMessageItem]:
    """优先使用 WorkingMemoryMessages 携带的结构化元数据构建索引，纯文本 Mock 场景回退正则解析。"""
    items_by_id = getattr(recent_context_msgs, "items_by_id", None)
    if isinstance(items_by_id, dict):
        index: dict[int, ContextMessageItem] = {}
        for mid, item in items_by_id.items():
            msg_id = int(item.get("message_id", mid))
            reply_id = item.get("reply_to_message_id")
            is_self = bool(item.get("is_self"))
            is_bot = bool(item.get("is_bot") or is_self)
            index[msg_id] = ContextMessageItem(
                message_id=msg_id,
                reply_to_message_id=int(reply_id) if reply_id is not None else None,
                speaker=(str(item.get("speaker") or "群友").strip() or "群友"),
                text=str(item.get("text") or "").strip(),
                role=str(item.get("role") or ("assistant" if is_self else "user")),
                is_bot=is_bot,
                is_self=is_self,
            )
        return index
    return parse_working_memory_index(recent_context_msgs)


def resolve_proactive_target(
    parsed: ProactiveTaskMeta,
    decision: Any,
    context_index: dict[int, ContextMessageItem],
) -> ProactiveTargetResolution:
    """结合打分决策与工作记忆索引解析 Stage 4 最终回复目标与目标消息内容。"""
    if not parsed.is_hot_velocity:
        ctx_item = context_index.get(parsed.message_id)
        speaker = (ctx_item.speaker if ctx_item and ctx_item.speaker else parsed.speaker) or "群友"
        text = ctx_item.text if (ctx_item and ctx_item.text) else parsed.text
        parent_id = ctx_item.reply_to_message_id if ctx_item else parsed.reply_to_parent_id
        return ProactiveTargetResolution(
            reply_to_message_id=parsed.message_id,
            target_speaker=speaker,
            target_text=text,
            parent_message_id=parent_id,
        )

    raw_reply_id = getattr(decision, "reply_to_message_id", None)
    if not raw_reply_id:
        return ProactiveTargetResolution(
            reply_to_message_id=None,
            target_speaker=None,
            target_text=None,
            parent_message_id=None,
        )

    ctx_item = context_index.get(raw_reply_id)
    if ctx_item is None:
        logger.warning(
            "群组 %s 打分模型返回了不在当前工作记忆中的 reply_to_message_id=%s，回退为不回复单条消息",
            parsed.chat_id,
            raw_reply_id,
        )
        return ProactiveTargetResolution(
            reply_to_message_id=None,
            target_speaker=None,
            target_text=None,
            parent_message_id=None,
        )

    if ctx_item.is_bot:
        logger.warning(
            "群组 %s 打分模型选中了 Bot/自身消息 reply_to_message_id=%s，回退为不回复单条消息",
            parsed.chat_id,
            raw_reply_id,
        )
        return ProactiveTargetResolution(
            reply_to_message_id=None,
            target_speaker=None,
            target_text=None,
            parent_message_id=None,
        )

    return ProactiveTargetResolution(
        reply_to_message_id=ctx_item.message_id,
        target_speaker=ctx_item.speaker,
        target_text=ctx_item.text,
        parent_message_id=ctx_item.reply_to_message_id,
    )


def _wrap_untrusted_chat_block(content: str) -> str:
    safe_content = _UNTRUSTED_TAG_RE.sub(r"&lt;\1&gt;", content)
    return f"<untrusted_chat_history>\n{safe_content}\n</untrusted_chat_history>"


def _sanitize_reason(reason: str | None) -> str:
    collapsed = " ".join((reason or "").split()).strip()
    if not collapsed:
        return ""
    return _UNTRUSTED_TAG_RE.sub(r"&lt;\1&gt;", collapsed).replace("【", "[").replace("】", "]")


def _format_target_context_block(
    reply_to_message_id: int,
    speaker: str | None,
    text: str | None,
    parent_id: int | None = None,
    parent_speaker: str | None = None,
    parent_text: str | None = None,
    parent_is_bot: bool = False,
    parent_is_self: bool = False,
) -> str:
    target_speaker = (speaker or "群友").strip() or "群友"
    target_payload_lines = [f"发言人：{target_speaker}"]
    if text:
        target_payload_lines.append(f"原文：{text}")
    lines = [
        f"【待回复的目标消息】message_id={reply_to_message_id}",
        _wrap_untrusted_chat_block("\n".join(target_payload_lines)),
    ]
    if parent_id and (parent_speaker is not None or parent_text is not None):
        p_speaker = (parent_speaker or "群友").strip() or "群友"
        if parent_is_self:
            p_speaker = f"{p_speaker} (本助手)"
        elif parent_is_bot:
            p_speaker = f"{p_speaker} [外部Bot]"
        parent_payload_lines = [f"发言人：{p_speaker}"]
        if parent_text:
            parent_payload_lines.append(f"原文：{parent_text}")
        lines.append(f"【该目标消息回复的前文】message_id={parent_id}")
        lines.append(_wrap_untrusted_chat_block("\n".join(parent_payload_lines)))
    return "\n".join(lines)


def _build_banter_user_prompt(
    speaker: str | None,
    text: str | None,
    sub_type: str,
    reply_to_message_id: int | None,
    decision_reason: str | None = None,
    parent_id: int | None = None,
    parent_speaker: str | None = None,
    parent_text: str | None = None,
    parent_is_bot: bool = False,
    parent_is_self: bool = False,
) -> str:
    """按热聊触发模式生成幽默搭子模式的用户提示词。"""
    clean_reason = _sanitize_reason(decision_reason)
    reason_line = f"\n【切入角度参考】{clean_reason}" if clean_reason else ""

    if reply_to_message_id:
        target_block = _format_target_context_block(
            reply_to_message_id,
            speaker,
            text,
            parent_id=parent_id,
            parent_speaker=parent_speaker,
            parent_text=parent_text,
            parent_is_bot=parent_is_bot,
            parent_is_self=parent_is_self,
        )
        return (
            "【系统触发】决策评估决定直接回复该条群聊消息（你的回复将以 Telegram Reply 形式挂在它下方）。\n"
            f"{target_block}{reason_line}\n"
            "【强约束】你必须紧扣上述【待回复的目标消息】内容与直接语境进行机智接梗、立Flag呼应或善意调侃（30~50 字以内）；"
            "严禁忽略该目标消息而去回复上下文中其他无关人的发言，也不要泛泛总结全场。"
        )

    if sub_type == "hot_velocity":
        return (
            f"【系统触发】群内多位群友正在高频热烈交流，决策评估决定直接在群内发言（不回复特定单条消息）。{reason_line}\n"
            "请结合当前群聊气氛与整体上下文，自主决定是否检索记忆，直接插一句 30~50 字以内、幽默风趣且高情商的机智接梗/气氛总结。"
        )
    fallback_block = _wrap_untrusted_chat_block(f"发言人：{speaker or '群友'}\n原文：{text or ''}")
    return (
        f"【系统触发】群内多位群友正在高频热烈交流。\n{fallback_block}{reason_line}\n"
        "请结合当前群聊气氛与话题，自主决定是否检索记忆，直接插一句 30~50 字以内、幽默风趣且高情商的机智接梗/气氛总结。"
    )


def build_proactive_generation_prompts(
    decision_type: str,
    base_prompt: str | None,
    speaker: str | None,
    text: str | None,
    sub_type: str,
    reply_to_message_id: int | None,
    decision_reason: str | None = None,
    parent_id: int | None = None,
    parent_speaker: str | None = None,
    parent_text: str | None = None,
    parent_is_bot: bool = False,
    parent_is_self: bool = False,
) -> tuple[str | None, str] | None:
    """根据决策模式构造 `(custom_system_prompt, user_prompt)`。"""
    clean_reason = _sanitize_reason(decision_reason)
    reason_line = f"\n【介入评估原因】{clean_reason}" if clean_reason else ""

    if decision_type == "UTILITY":
        if reply_to_message_id:
            target_speaker = (speaker or "群友").strip() or "群友"
            target_block = _format_target_context_block(
                reply_to_message_id,
                target_speaker,
                text,
                parent_id=parent_id,
                parent_speaker=parent_speaker,
                parent_text=parent_text,
                parent_is_bot=parent_is_bot,
                parent_is_self=parent_is_self,
            )
            return (
                base_prompt,
                "【系统触发】你的回复将直接作为 Telegram Reply 挂在目标消息下方，请紧扣该目标消息解答，切勿答非所问。\n"
                f"{target_block}{reason_line}\n"
                "必要时可调用历史检索或搜索工具核实，简明扼要地给出准确解答（若上述目标消息中使用第一人称“我”，即指代该目标消息的发言人）。",
            )
        if speaker and text:
            fallback_block = _wrap_untrusted_chat_block(f"发言人：{speaker}\n原文：{text}")
            return (
                base_prompt,
                f"【系统触发】请针对以下群友提问或讨论简明扼要地解答：\n{fallback_block}{reason_line}",
            )
        return (
            base_prompt,
            f"【系统触发】群内正在讨论需要解答的问题。{reason_line}\n"
            "请结合最近群聊上下文，简明扼要地解答群友尚未解决的疑问。",
        )
    if decision_type == "BANTER":
        sys_prompt = f"{base_prompt or ''}\n\n{BANTER_SYSTEM_INSTRUCTION}".strip()
        user_prompt = _build_banter_user_prompt(
            speaker,
            text,
            sub_type,
            reply_to_message_id,
            decision_reason=decision_reason,
            parent_id=parent_id,
            parent_speaker=parent_speaker,
            parent_text=parent_text,
            parent_is_bot=parent_is_bot,
            parent_is_self=parent_is_self,
        )
        return sys_prompt, user_prompt
    return None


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
