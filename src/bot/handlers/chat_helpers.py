"""群聊 Agent 处理器辅助函数（输入解析、负反馈惩罚、积分结算与短事务上下文加载）。"""

import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import redis.asyncio as aioredis
from aiogram.types import Message, MessageReactionUpdated

from src.bot.utils.chat_status import (
    get_chat_language,
    invalidate_chat_proactive_config,
    sync_redis_cache_value,
)
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository, LLMRepository
from src.db.session import SessionFactory
from src.i18n import (
    LOCALE_ZH_CN,
    extract_telegram_language_code,
    resolve_chat_locale,
    t,
)
from src.services.billing import (
    DEFAULT_DAILY_CREDITS_LIMIT,
    LLMCallUsage,
    append_quota_footer,
)
from src.services.global_config import get_global_config
from src.services.global_config_schema import normalize_chat_max_iterations
from src.services.ingestion import push_message_to_stream
from src.services.llm_config import (
    LLMConfigError,
    LLMNotConfiguredError,
    ResolvedLLMConfig,
    resolve_chat_llm_config,
)
from src.services.memory import memory_service
from src.services.persona import resolve_effective_system_prompt
from src.services.proactive.state import ProactiveStateManager
from src.services.tts.config import resolve_chat_tts_config
from src.services.tts.types import ResolvedTTSConfig
from src.services.user_memory.constants import (
    DEFAULT_USER_MEMORY_MAX_ITEMS,
    DEFAULT_USER_MEMORY_MODE,
    mode_is_enabled,
    normalize_user_memory_mode,
)
from src.services.user_memory.service import user_memory_service

logger = logging.getLogger("chimey.chat")

NEGATIVE_FEEDBACK_PATTERN = re.compile(
    r"(?:闭嘴|别吵|吵死了|没问你|别插嘴|安静点?|撤回|快滚|滚一边去"
    r"|\b(?:shut\s+up|stfu|be\s+quiet|quiet\s+down|stop\s+talking|nobody\s+asked|didn'?t\s+ask(?:\s+you)?|go\s+away|butt\s+out)\b)",
    re.IGNORECASE,
)
NEGATIVE_REACTION_EMOJIS = frozenset({"👎", "💩", "🤮"})

# 非激活群组友好提示的按群冷却（秒），避免持续 @ 机器人导致刷屏
INACTIVE_PROMPT_COOLDOWN_SECONDS = 300

# 空消息用法说明冷却（秒）：按“群+用户”去重，避免空 @ 刷屏
EMPTY_USAGE_COOLDOWN_SECONDS = 30


@dataclass(slots=True)
class ChatAgentContext:
    """短只读会话中加载的群聊问答标量上下文，不持有 ORM 对象。"""

    timezone_str: str
    custom_system_prompt: str | None
    daily_limit: float
    llm_cfg: ResolvedLLMConfig
    recent_context: list[dict[str, str]]
    tts_cfg: ResolvedTTSConfig | None = None
    max_iterations: int | None = None
    locale: str = LOCALE_ZH_CN
    user_memory_mode: str = DEFAULT_USER_MEMORY_MODE
    user_memory_max_items: int = DEFAULT_USER_MEMORY_MAX_ITEMS
    user_memory_block: str | None = None
    group_memory_block: str | None = None


def _is_msg_like(obj: Any) -> bool:
    """与 throttler 一致的鸭子类型判断：测试中 message 常为 MagicMock。"""
    return isinstance(obj, Message) or (hasattr(obj, "chat") and hasattr(obj, "from_user"))


def extract_invoking_message(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Message | None:
    """从 handler 调用参数中提取 Message 对象。"""
    for arg in args:
        if _is_msg_like(arg):
            return arg  # type: ignore[return-value]
    kw_msg = kwargs.get("message")
    return kw_msg if _is_msg_like(kw_msg) else None  # type: ignore[return-value]


def clean_query_text(raw_text: str, bot_username: str | None) -> str:
    """清除提问中针对机器人的 /ask 命令前缀以及 @mention 文本"""
    if not raw_text:
        return ""
    text = raw_text.strip()
    if bot_username:
        text = re.sub(
            rf"^/ask(?:@{re.escape(bot_username)})?(?:\s+|$)",
            "",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(
            rf"(?<![A-Za-z0-9_/])@{re.escape(bot_username)}(?![A-Za-z0-9_])",
            "",
            text,
            flags=re.IGNORECASE,
        )
    else:
        text = re.sub(r"^/ask(?:\s+|$)", "", text, flags=re.IGNORECASE)
    return text.strip()


def extract_reply_info(message: Message) -> dict[str, Any] | None:
    """提取消息中的被回复目标元数据（发言人、目标消息 ID 与 Quote 选中文本）"""
    if not message.reply_to_message:
        return None
    r_msg = message.reply_to_message
    r_user = r_msg.from_user
    r_speaker = (r_user.full_name or r_user.username or "群友") if r_user else "群友"
    quote_text = None
    if hasattr(message, "quote") and message.quote and message.quote.text:
        quote_text = message.quote.text.strip()
        if len(quote_text) > 50:
            quote_text = quote_text[:47] + "..."
    return {"message_id": r_msg.message_id, "speaker": r_speaker, "quote_text": quote_text}


async def should_send_empty_usage(
    redis_client: aioredis.Redis | None, chat_id: int, user_id: int
) -> bool:
    """空消息用法说明按“群+用户”冷却；Redis 不可用时降级为直接发送。"""
    try:
        r = redis_client or get_redis_client()
        return bool(
            await r.set(
                f"tg:empty_usage_cd:{chat_id}:{user_id}",
                "1",
                ex=EMPTY_USAGE_COOLDOWN_SECONDS,
                nx=True,
            )
        )
    except Exception:
        return True


def is_negative_feedback_reply(message: Message, user_query: str, bot_id: int) -> bool:
    """判断消息是否为针对机器人的明确负向反馈回复。"""
    is_reply_to_bot = bool(
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == bot_id
    )
    return bool(is_reply_to_bot and NEGATIVE_FEEDBACK_PATTERN.search(user_query.strip()))


async def apply_negative_feedback_penalty(
    session_factory: SessionFactory,
    chat_repo: ChatRepository,
    redis_client: aioredis.Redis,
    chat_id: int,
) -> int:
    """记录负反馈惩罚并在独立写事务提交后按需关闭 Redis 主动发言缓存。

    顺序说明：DB 更新需要 Redis 窗口计数（window_count），故 Redis ZADD 仍先行；
    若 DB 提交失败，用 ZREM 补偿删掉本次刚写入的成员，避免 Redis/DB 镜像差 1
    （成员为毫秒时间戳字符串，与 ProactiveStateManager.record_negative_feedback
    的成员格式一致，显式传入 now_ts 以便失败时能精确补偿）。
    """
    state_mgr = ProactiveStateManager(redis_client)
    now_ts = time.time()
    window_count = await state_mgr.record_negative_feedback(chat_id, now_ts=now_ts)

    update_kwargs: dict[str, Any] = {"proactive_negative_feedback_count": window_count}
    if window_count >= 3:
        update_kwargs["proactive_enabled"] = False
    try:
        async with session_factory.begin() as session:
            await chat_repo.update_proactive_config(session, chat_id=chat_id, **update_kwargs)
    except Exception:
        member = f"{int(now_ts * 1000)}"
        try:
            await redis_client.zrem(f"tg:proactive:neg_feedbacks:{chat_id}", member)
        except Exception as comp_exc:
            logger.warning(
                "负反馈 DB 写失败后补偿删除 Redis 成员失败 (chat=%s, member=%s): %s",
                chat_id, member, comp_exc,
            )
        raise

    await state_mgr.set_penalty(chat_id, penalty_seconds=14400)
    if window_count >= 3:
        await sync_redis_cache_value(redis_client, f"tg:chat:{chat_id}:proactive_enabled", "0")
        await invalidate_chat_proactive_config(redis_client, chat_id)
    return window_count


async def safe_record_usage_list(
    session_factory: SessionFactory,
    l_repo: LLMRepository,
    chat_id: int,
    user_id: int | None,
    message_id: int,
    records: list[LLMCallUsage],
) -> None:
    """在独立写事务中安全持久化本次问答的 Token 流水；DB 异常只告警不阻断回复。"""
    if not records:
        return
    try:
        async with session_factory.begin() as session:
            for rec in records:
                await l_repo.record_usage(
                    session=session,
                    chat_id=chat_id,
                    user_id=user_id,
                    message_id=message_id,
                    scene=rec.scene or "agent_chat",
                    counts_toward_quota=True,
                    provider_name=rec.provider_name,
                    model_key=rec.model_key,
                    prompt_tokens=rec.prompt_tokens,
                    cached_tokens=rec.cached_tokens,
                    completion_tokens=rec.completion_tokens,
                    credits_cost=rec.credits_cost,
                )
    except Exception as exc:
        logger.warning("记录群聊问答积分流水异常 (chat=%s): %s", chat_id, exc)


def _extract_usage_summary(reply_obj: Any) -> tuple[float, int, list[LLMCallUsage]]:
    """提取 Agent 调用产出的总积分、Token 与逐次流水列表。"""
    if not hasattr(reply_obj, "usage_records"):
        return 0.0, 0, []
    total_credits = float(getattr(reply_obj, "total_credits", 0.0) or 0.0)
    records: list[LLMCallUsage] = list(getattr(reply_obj, "usage_records", None) or [])
    total_tokens = int(
        getattr(reply_obj, "total_tokens", 0)
        or (
            int(getattr(reply_obj, "prompt_tokens", 0) or 0)
            + int(getattr(reply_obj, "completion_tokens", 0) or 0)
        )
    )
    if total_tokens == 0 and records:
        total_tokens = sum(r.prompt_tokens + r.completion_tokens for r in records)
    return total_credits, total_tokens, records


async def settle_usage_and_append_footer(
    session_factory: SessionFactory,
    l_repo: LLMRepository,
    chat_id: int,
    user_id: int | None,
    message_id: int,
    timezone_str: str,
    daily_limit: float,
    reply_obj: Any,
    clean_reply: str,
    locale: str | None = None,
) -> str:
    """持久化本次问答 Token 流水，并按全局回复消耗提示策略决定是否追加积分尾巴。"""
    total_credits, total_tokens, records = _extract_usage_summary(reply_obj)
    await safe_record_usage_list(session_factory, l_repo, chat_id, user_id, message_id, records)
    footer_mode = get_global_config().usage_footer_mode
    if footer_mode == "off" or (footer_mode == "auto" and total_credits <= 0.0):
        return (clean_reply or "").rstrip()
    try:
        async with session_factory() as session:
            raw_used = await l_repo.get_daily_quota_used(session, chat_id, timezone_str)
    except Exception as exc:
        logger.warning("查询群今日已用积分异常 (chat=%s): %s", chat_id, exc)
        raw_used = total_credits
    used_today = float(raw_used) if isinstance(raw_used, (int, float)) else total_credits
    remaining = max(0.0, float(daily_limit) - max(used_today, total_credits))
    return append_quota_footer(
        clean_reply,
        cost=total_credits,
        remaining=remaining,
        daily_limit=daily_limit,
        total_tokens=total_tokens,
        locale=locale,
    )


async def resolve_message_chat_locale(
    redis_client: aioredis.Redis | None,
    message: Message,
    session_factory: SessionFactory | None = None,
) -> str:
    """解析群聊消息的有效界面语言（优先读 Redis 缓存，未命中回源 DB，最后按全局/客户端回退）。"""
    chat_lang: str | None = None
    if redis_client is not None:
        try:
            if session_factory is not None:
                chat_lang = await get_chat_language(
                    redis_client, message.chat.id, session_factory=session_factory
                )
            else:
                raw = await redis_client.get(f"tg:chat:{message.chat.id}:language")
                if isinstance(raw, bytes):
                    chat_lang = raw.decode("utf-8").strip() or None
                elif isinstance(raw, str):
                    chat_lang = raw.strip() or None
        except Exception:
            chat_lang = None
    return resolve_chat_locale(
        chat_lang,
        client_language_code=extract_telegram_language_code(message),
    )


async def load_chat_agent_context(
    session_factory: SessionFactory,
    c_repo: ChatRepository,
    chat_id: int,
    message_id: int,
    quoted_message_id: int | None,
    bot_id: int,
    *,
    client_language_code: str | None = None,
    sender_info: tuple[int, str] | None = None,
    quoted_info: tuple[int, str] | None = None,
) -> tuple[ChatAgentContext | None, str | None]:
    """短只读事务：读取群配置、解析按群 LLM 配置并装配工作记忆与用户/群热记忆。"""
    async with session_factory() as session:
        chat_record = await c_repo.get_chat(session, chat_id)
        timezone_str = chat_record.timezone if chat_record else "Asia/Shanghai"
        raw_lang = getattr(chat_record, "language", None) if chat_record else None
        locale = resolve_chat_locale(
            raw_lang if isinstance(raw_lang, str) else None,
            client_language_code=client_language_code,
        )
        custom_system_prompt = resolve_effective_system_prompt(chat_record)
        raw_limit = getattr(chat_record, "agent_daily_limit", None) if chat_record else None
        daily_limit = (
            float(raw_limit) if isinstance(raw_limit, (int, float)) else DEFAULT_DAILY_CREDITS_LIMIT
        )
        max_iterations = normalize_chat_max_iterations(
            getattr(chat_record, "agent_max_iterations", None) if chat_record else None
        )
        raw_mem_mode = getattr(chat_record, "user_memory_mode", None) if chat_record else None
        user_memory_mode = normalize_user_memory_mode(raw_mem_mode if isinstance(raw_mem_mode, str) else None)
        raw_mem_max = getattr(chat_record, "user_memory_max_items", None) if chat_record else None
        user_memory_max_items = (
            raw_mem_max
            if isinstance(raw_mem_max, int) and not isinstance(raw_mem_max, bool) and raw_mem_max > 0
            else DEFAULT_USER_MEMORY_MAX_ITEMS
        )
        try:
            llm_cfg = await resolve_chat_llm_config(session, chat_id, c_repo, locale=locale)
        except LLMNotConfiguredError:
            return None, f"⚠️ {t('chat.llm_not_configured', locale)}"
        except LLMConfigError as exc:
            return None, f"⚠️ {exc}"
        tts_cfg = await resolve_chat_tts_config(session, chat_id, chat_record=chat_record)
        recent_context = await memory_service.build_working_memory(
            session=session,
            chat_id=chat_id,
            reply_to_message_id=quoted_message_id,
            current_message_id=message_id,
            timezone_str=timezone_str,
            bot_id=bot_id,
        )
        user_memory_block: str | None = None
        group_memory_block: str | None = None
        if mode_is_enabled(user_memory_mode) or sender_info is not None:
            try:
                user_memory_block, group_memory_block = (
                    await user_memory_service.build_hot_memory_context(
                        session,
                        chat_id=chat_id,
                        chat_memory_mode=user_memory_mode,
                        timezone_str=timezone_str,
                        sender=sender_info,
                        quoted=quoted_info,
                        recent_context=recent_context,
                    )
                )
            except Exception as exc:
                logger.debug("加载群 %s 热用户/群记忆降级跳过: %s", chat_id, exc)
    return ChatAgentContext(
        timezone_str=timezone_str,
        custom_system_prompt=custom_system_prompt,
        daily_limit=daily_limit,
        llm_cfg=llm_cfg,
        recent_context=recent_context,
        tts_cfg=tts_cfg,
        max_iterations=max_iterations,
        locale=locale,
        user_memory_mode=user_memory_mode,
        user_memory_max_items=user_memory_max_items,
        user_memory_block=user_memory_block,
        group_memory_block=group_memory_block,
    ), None


async def push_reply_chunks_to_stream(
    redis_client: aioredis.Redis,
    user_message_id: int,
    sent_messages: list[Any],
    source_chunks: list[str],
    bot_id: int | None = None,
) -> None:
    """将已发送的机器人回复按发送前原文分段推入 Redis Stream 管道。"""
    resolved_bot_id = bot_id if isinstance(bot_id, int) and not isinstance(bot_id, bool) else None
    for idx, sent_msg in enumerate(sent_messages[: len(source_chunks)]):
        await push_message_to_stream(
            redis_client=redis_client,
            message=sent_msg,
            is_self=True,
            reply_to_message_id=user_message_id if idx == 0 else None,
            text_override=source_chunks[idx],
            bot_id=resolved_bot_id,
        )


def has_added_negative_reaction(event: MessageReactionUpdated) -> bool:
    """判断本次 Reaction 变更中是否新增了负向评价表情。"""
    new_emojis = {r.emoji for r in event.new_reaction if hasattr(r, "emoji") and r.emoji}
    old_emojis = {r.emoji for r in event.old_reaction if hasattr(r, "emoji") and r.emoji}
    return bool((new_emojis - old_emojis) & NEGATIVE_REACTION_EMOJIS)
