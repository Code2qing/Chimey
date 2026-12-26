"""主动交互任务数据解析、资格校验与生成提示词构造辅助函数。"""

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from src.bot.utils.chat_status import (
    DEFAULT_PROACTIVE_MAX_DAILY_BANTER,
    DEFAULT_PROACTIVE_MIN_MESSAGE_GAP,
    ChatProactiveSnapshot,
)
from src.services.agent_prompt import wrap_untrusted_chat_block
from src.services.global_config_schema import normalize_chat_max_iterations
from src.services.persona import resolve_effective_system_prompt
from src.services.proactive.state import is_in_quiet_hours

logger = logging.getLogger("chimey.proactive.worker")

BANTER_SYSTEM_INSTRUCTION = (
    "[Active Scene Directive — Witty Groupmate Mode]\n"
    "You are proactively joining the discussion as a socially savvy, witty groupmate.\n"
    "1. Goal: Deliver a single crisp, lighthearted, well-calibrated remark or playful callback "
    "(a short one-liner — under ~50 CJK chars or ~30 English words; drop in naturally and never ramble). "
    "Match the exact language the group is currently chatting in.\n"
    "2. Tact & Empathy Rules (Critical):\n"
    "   - Warm humor: Tease like a close friend who gets a smile — never be sarcastic, harsh, mean-spirited, or passive-aggressive;\n"
    "   - Save face: Even when playfully calling out a broken promise or bold claim, keep it light and endearing — never publicly embarrass anyone;\n"
    "   - No hostility or empty filler: Never insult, swear, nitpick, or reply with empty filler ('haha true', '+1');\n"
    "3. Tool Use & Focus: You may optionally call memory/search tools to surface fun callbacks (e.g. past bold promises); "
    "if a specific target message is designated below, stay tightly anchored to it; otherwise improvise naturally on the room's vibe."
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
    agent_max_iterations: int | None = None
    language: str | None = None
    user_memory_block: str | None = None
    group_memory_block: str | None = None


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


def find_snapshot_ineligible_reason(
    snap: ChatProactiveSnapshot, parsed: ProactiveTaskMeta
) -> str | None:
    """基于 Redis 缓存快照做 Stage 2 零 DB 前置资格校验。"""
    if not snap.is_active:
        return "未激活 (is_active=False)"
    if not snap.proactive_enabled:
        return "未开启主动讨论 (proactive_enabled=False)"
    if snap.proactive_mode == "utility_only" and parsed.track != "utility":
        return f"处于 utility_only 模式，跳过 {parsed.track}"
    if snap.proactive_mode == "banter_only" and parsed.track != "banter":
        return f"处于 banter_only 模式，跳过 {parsed.track}"
    if is_in_quiet_hours(snap.quiet_hours, snap.timezone):
        return f"处于免打扰静默时段 ({snap.quiet_hours}, {snap.timezone})"
    return None


def build_chat_config_from_snapshot(
    snap: ChatProactiveSnapshot,
    parsed: ProactiveTaskMeta,
    chat_title: str = "Telegram Group",
    custom_system_prompt: str | None = None,
) -> PreparedChatConfig:
    """基于 Redis 缓存快照组装不可变群配置对象。"""
    cooldown_sec = (
        snap.cooldown_utility if parsed.track == "utility" else snap.cooldown_banter
    )
    return PreparedChatConfig(
        chat_title=chat_title,
        timezone_str=snap.timezone,
        custom_system_prompt=custom_system_prompt,
        cooldown_sec=cooldown_sec,
        min_msg_gap=snap.min_message_gap,
        max_daily_banter=snap.max_daily_banter,
        chat_bot_id=snap.bot_id,
        language=getattr(snap, "language", None),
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
    max_iter = normalize_chat_max_iterations(getattr(chat, "agent_max_iterations", None))
    return PreparedChatConfig(
        chat_title=chat.title,
        timezone_str=chat.timezone,
        custom_system_prompt=resolve_effective_system_prompt(chat),
        cooldown_sec=cooldown_sec,
        min_msg_gap=raw_gap if raw_gap is not None else DEFAULT_PROACTIVE_MIN_MESSAGE_GAP,
        max_daily_banter=raw_banter if raw_banter is not None else DEFAULT_PROACTIVE_MAX_DAILY_BANTER,
        chat_bot_id=getattr(chat, "bot_id", None),
        agent_max_iterations=max_iter,
        language=getattr(chat, "language", None),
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
    from sqlalchemy import literal, select

    from src.db.models import Message

    stmt = (
        select(literal(1))
        .where(
            Message.chat_id == chat_id,
            Message.reply_to_message_id == target_message_id,
            Message.message_id > target_message_id,
            Message.is_bot.is_(False),
            Message.is_self.is_(False),
        )
        .limit(1)
    )
    if (await session.execute(stmt)).scalar_one_or_none() is not None:
        logger.info("群组 %s 消息 %s 已被真人回复，取消主动介入", chat_id, target_message_id)
        return True
    followup_stmt = (
        select(Message.text)
        .where(
            Message.chat_id == chat_id,
            Message.user_id == trigger_user_id,
            Message.message_id > target_message_id,
        )
        .order_by(Message.message_id.asc())
        .limit(100)
    )
    solved_keywords = (
        "解决了",
        "搞定了",
        "弄好了",
        "没事了",
        "懂了",
        "好了好了",
        "谢谢大家",
        "solved",
        "fixed it",
        "got it",
        "figured it out",
        "never mind",
        "nvm",
        "all good",
        "thanks everyone",
        "thank you all",
    )
    for (f_text,) in (await session.execute(followup_stmt)).all():
        lower_text = (f_text or "").lower()
        if any(kw in lower_text for kw in solved_keywords):
            logger.info("群组 %s 提问者已解决问题，取消主动介入", chat_id)
            return True
    return False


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


def build_working_memory_index(
    recent_context_msgs: list[dict[str, str]],
) -> dict[int, ContextMessageItem]:
    """仅基于 WorkingMemoryMessages 携带的结构化元数据构建 message_id 索引表。"""
    items_by_id = getattr(recent_context_msgs, "items_by_id", None)
    if not isinstance(items_by_id, dict):
        return {}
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


_wrap_untrusted_chat_block = wrap_untrusted_chat_block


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
    target_speaker = (speaker or "Member").strip() or "Member"
    target_payload_lines = [f"Speaker: {target_speaker}"]
    if text:
        target_payload_lines.append(f"Message: {text}")
    lines = [
        f"[Target Message to Reply To] message_id={reply_to_message_id}",
        _wrap_untrusted_chat_block("\n".join(target_payload_lines)),
    ]
    if parent_id and (parent_speaker is not None or parent_text is not None):
        p_speaker = (parent_speaker or "Member").strip() or "Member"
        if parent_is_self:
            p_speaker = f"{p_speaker} (assistant)"
        elif parent_is_bot:
            p_speaker = f"{p_speaker} [External Bot]"
        parent_payload_lines = [f"Speaker: {p_speaker}"]
        if parent_text:
            parent_payload_lines.append(f"Message: {parent_text}")
        lines.append(f"[Parent Message Being Replied To] message_id={parent_id}")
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
    reason_line = f"\n[Suggested Angle] {clean_reason}" if clean_reason else ""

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
            "[System Trigger] The gatekeeper decided to reply directly to this group message "
            "(your response will be sent as a Telegram Reply attached to it).\n"
            f"{target_block}{reason_line}\n"
            "[Hard Constraint] Stay tightly focused on the [Target Message to Reply To] and its immediate context "
            "with a short, witty, friendly one-liner in the group's active language; do NOT ignore it to answer unrelated members or give a generic room summary."
        )

    if sub_type == "hot_velocity":
        return (
            f"[System Trigger] Multiple members are chatting energetically; the gatekeeper decided to post a general remark in the group (not replying to one message).{reason_line}\n"
            "Match the group's active language and mood, optionally check memory if helpful, and chime in with a concise, witty, socially savvy one-liner."
        )
    fallback_block = _wrap_untrusted_chat_block(f"Speaker: {speaker or 'Member'}\nMessage: {text or ''}")
    return (
        f"[System Trigger] Multiple members are chatting energetically.\n{fallback_block}{reason_line}\n"
        "Match the group's active language and mood, optionally check memory if helpful, and chime in with a concise, witty, socially savvy one-liner."
    )


@dataclass(frozen=True, slots=True)
class ProactiveGenerationPrompts:
    """主动交互 Stage 4 生成提示词集合（拆分群人设与场景指令以保持前缀缓存）。"""

    custom_system_prompt: str | None
    user_prompt: str
    scene_instruction: str | None = None


def _build_utility_user_prompt(
    speaker: str | None,
    text: str | None,
    reply_to_message_id: int | None,
    decision_reason: str | None = None,
    parent_id: int | None = None,
    parent_speaker: str | None = None,
    parent_text: str | None = None,
    parent_is_bot: bool = False,
    parent_is_self: bool = False,
) -> str:
    """构造 UTILITY 实用解答模式的用户提示词。"""
    clean_reason = _sanitize_reason(decision_reason)
    reason_line = f"\n[Gatekeeper Reason] {clean_reason}" if clean_reason else ""
    if reply_to_message_id:
        target_speaker = (speaker or "Member").strip() or "Member"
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
            "[System Trigger] Your response will be sent directly as a Telegram Reply to the target message below — "
            "address it directly and concisely in the same language.\n"
            f"{target_block}{reason_line}\n"
            "Use history retrieval or web search tools if needed to verify facts (if the target message uses first-person pronouns like 'I'/'me', they refer to that message's speaker)."
        )
    if speaker and text:
        fallback_block = _wrap_untrusted_chat_block(f"Speaker: {speaker}\nMessage: {text}")
        return f"[System Trigger] Concisely answer the following group question in the same language:\n{fallback_block}{reason_line}"
    return (
        f"[System Trigger] The group has an unanswered question.{reason_line}\n"
        "Use recent chat context (and tools if needed) to provide a concise, helpful answer in the group's language."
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
) -> ProactiveGenerationPrompts | None:
    """根据决策模式构造主动生成提示词（群人设、用户触发词、独立场景系统指令）。"""
    if decision_type == "UTILITY":
        user_prompt = _build_utility_user_prompt(
            speaker, text, reply_to_message_id,
            decision_reason=decision_reason,
            parent_id=parent_id, parent_speaker=parent_speaker, parent_text=parent_text,
            parent_is_bot=parent_is_bot, parent_is_self=parent_is_self,
        )
        return ProactiveGenerationPrompts(custom_system_prompt=base_prompt, user_prompt=user_prompt)
    if decision_type == "BANTER":
        user_prompt = _build_banter_user_prompt(
            speaker, text, sub_type, reply_to_message_id,
            decision_reason=decision_reason,
            parent_id=parent_id, parent_speaker=parent_speaker, parent_text=parent_text,
            parent_is_bot=parent_is_bot, parent_is_self=parent_is_self,
        )
        return ProactiveGenerationPrompts(
            custom_system_prompt=base_prompt,
            user_prompt=user_prompt,
            scene_instruction=BANTER_SYSTEM_INSTRUCTION,
        )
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
