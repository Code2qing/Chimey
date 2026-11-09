import asyncio
import functools
import logging
import re
from collections.abc import Callable
from typing import Any

import litellm
import redis.asyncio as aioredis
from aiogram import Bot, Router
from aiogram.types import Message, MessageReactionUpdated
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.filters.invocation import BotInvocationFilter, BotInvokedInactiveFilter
from src.bot.utils.chat_status import set_chat_proactive_config
from src.bot.utils.media import extract_and_download_photo, extract_target_photo
from src.bot.utils.sender import (
    resolve_telegram_message_links,
    safe_send_message,
    split_message_text,
)
from src.bot.utils.throttler import rate_limit_and_lock
from src.config import settings
from src.db.redis import get_redis_client
from src.db.repositories import (
    ChatRepository,
    LLMRepository,
    MessageRepository,
)
from src.db.repositories import (
    chat_repo as default_chat_repo,
)
from src.db.repositories import (
    llm_repo as default_llm_repo,
)
from src.db.repositories import (
    message_repo as default_message_repo,
)
from src.services.agent import AgentService
from src.services.billing import (
    DEFAULT_DAILY_CREDITS_LIMIT,
    LLMCallUsage,
    append_quota_footer,
)
from src.services.ingestion import push_message_to_stream
from src.services.llm_config import LLMConfigError, resolve_chat_llm_config
from src.services.memory import MemoryService
from src.services.proactive.state import ProactiveStateManager

logger = logging.getLogger("memoflow.chat")

NEGATIVE_FEEDBACK_PATTERN = re.compile(
    r"(?:闭嘴|别吵|吵死了|没问你|别插嘴|安静点?|撤回|快滚|滚一边去)",
    re.IGNORECASE,
)

# 非激活群组友好提示的按群冷却（秒），避免持续 @ 机器人导致刷屏
INACTIVE_PROMPT_COOLDOWN_SECONDS = 300


async def check_and_handle_negative_feedback(
    message: Message,
    bot: Bot,
    session: AsyncSession,
    chat_repo: ChatRepository,
    redis_client: aioredis.Redis,
    user_query: str,
    bot_id: int,
) -> bool:
    """检查并处理群友针对机器人的明确负反馈（如“闭嘴/别吵”），若命中则实施自适应惩罚静默并返回 True"""
    is_reply_to_bot = bool(
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == bot_id
    )
    if not (is_reply_to_bot and NEGATIVE_FEEDBACK_PATTERN.search(user_query.strip())):
        return False

    chat_id = message.chat.id
    state_mgr = ProactiveStateManager(redis_client)
    await state_mgr.set_penalty(chat_id, penalty_seconds=14400)

    # 基于 7 天滑动窗口统计有效负反馈次数 (支持自然衰减过期)
    window_count = await state_mgr.record_negative_feedback(chat_id)
    await chat_repo.update_proactive_config(
        session, chat_id=chat_id, proactive_negative_feedback_count=window_count
    )

    if window_count >= 3:
        await set_chat_proactive_config(
            redis_client, session, chat_id, proactive_enabled=False
        )
        await session.commit()
        notice = (
            "🤐 已为您保持安静。由于 7 天内多次收到负向反馈，我将停止在本群主动发言。\n"
            "管理员可随时在私聊中使用 `/set_proactive` 指令重新开启。"
        )
    else:
        await session.commit()
        notice = f"🤐 已为您保持安静，4 小时内我将不会再主动发言 (7天内负反馈累计: {window_count}/3)。"

    await safe_send_message(
        bot=bot,
        chat_id=chat_id,
        text=notice,
        reply_to_message_id=message.message_id,
        parse_mode="HTML",
    )
    return True

chat_router = Router(name="chat_router")


AGENT_USAGE_TEXT = (
    "👋 请直接告诉我你的问题。\n\n"
    "用法：\n"
    "- @我 + 问题\n"
    "- /ask + 问题\n"
    "- 直接回复我的消息提问\n"
    "- 发图提问：@我或回复我时附上图片"
)
# 空消息用法说明冷却（秒）：按“群+用户”去重，避免空 @ 刷屏
EMPTY_USAGE_COOLDOWN_SECONDS = 30


def empty_query_short_circuit():
    """空消息短路装饰器（必须位于 @rate_limit_and_lock 外层）。

    @/命令无内容时直接返回用法说明，完全不进入流控守卫：
    不消耗用户级/群级任何配额、不调 Agent（省 token）。
    用法说明按“群+用户”做短冷却防刷。
    """

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            message: Message | None = None
            # 与 throttler 一致的鸭子类型判断：测试中 message 常为 MagicMock
            def _is_msg(obj: Any) -> bool:
                return isinstance(obj, Message) or (
                    hasattr(obj, "chat") and hasattr(obj, "from_user")
                )

            for arg in args:
                if _is_msg(arg):
                    message = arg  # type: ignore
                    break
            if message is None:
                kw_msg = kwargs.get("message")
                if _is_msg(kw_msg):
                    message = kw_msg  # type: ignore
            if message is None:
                return await func(*args, **kwargs)

            bot: Bot = message.bot  # type: ignore
            bot_username = (await bot.get_me()).username
            user_query = clean_query_text(message.text or message.caption or "", bot_username)
            photo_list = getattr(message, "photo", None)
            has_photo = isinstance(photo_list, list) and bool(photo_list)
            if user_query or extract_reply_info(message) or has_photo:
                return await func(*args, **kwargs)

            # 空消息：冷却期内不重复发送用法说明
            chat_id = message.chat.id
            user_id = message.from_user.id if message.from_user else 0
            try:
                r = kwargs.get("redis_client") or get_redis_client()
                should_send = await r.set(
                    f"tg:empty_usage_cd:{chat_id}:{user_id}",
                    "1",
                    ex=EMPTY_USAGE_COOLDOWN_SECONDS,
                    nx=True,
                )
            except Exception:
                should_send = True  # Redis 不可用时降级为直接发送
            if should_send:
                await safe_send_message(
                    bot,
                    chat_id,
                    AGENT_USAGE_TEXT,
                    reply_to_message_id=message.message_id,
                )
            return None

        return wrapper

    return decorator


async def _keep_typing_alive(bot: Bot, chat_id: int) -> None:
    """每 4 秒向 Telegram 发送一次 typing 状态以维持客户端界面的输入状态动画"""
    try:
        while True:
            await bot.send_chat_action(chat_id=chat_id, action="typing")
            await asyncio.sleep(4.0)
    except asyncio.CancelledError:
        pass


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
        text = re.sub(rf"@{re.escape(bot_username)}", "", text, flags=re.IGNORECASE)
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

    return {
        "message_id": r_msg.message_id,
        "speaker": r_speaker,
        "quote_text": quote_text,
    }


async def resolve_user_query_and_image(
    bot: Bot,
    message: Message,
    bot_username: str | None,
    target_reply_info: dict[str, Any] | None,
) -> tuple[str, str | None]:
    """提取经过清理的用户提问文本，并按需提取图片 Base64 Data URL"""
    raw_text = message.text or message.caption or ""
    query = clean_query_text(raw_text, bot_username)
    image_data_url = await extract_and_download_photo(bot, message)
    if not query:
        if image_data_url:
            query = "请帮我查看并分析这张图片。"
        elif target_reply_info:
            query = "你怎么看这条消息？请简要评价或解答。"
    return query, image_data_url


@chat_router.message(BotInvokedInactiveFilter())
async def handle_inactive_group_prompt(
    message: Message,
    bot: Bot,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """非激活群组被呼叫时的友好提示。

    与 handle_agent_chat 的 filter 互斥（激活 vs 未激活），不会重复触发。
    按群冷却，避免有人持续 @ 机器人导致刷屏。
    """
    r = redis_client or get_redis_client()
    chat_id = message.chat.id
    cooldown_key = f"tg:chat:{chat_id}:inactive_prompt"
    try:
        if await r.get(cooldown_key):
            return
    except Exception:
        pass

    admin = (settings.INACTIVE_PROMPT_ADMIN_USERNAME or "").strip()
    if admin:
        contact = admin if admin.startswith("@") else f"@{admin}"
        contact_line = f"请联系 BOT 管理员 {contact} 激活本群后再试～"
    else:
        contact_line = "请联系 BOT 管理员激活本群后再试～"

    await safe_send_message(
        bot=bot,
        chat_id=chat_id,
        text=(
            "👋 您好！我是 **Memoflow**\n"
            "\n"
            "❗️本群尚未激活，我不会对任何消息进行回复，也不会存储索引本群消息\n"
            "\n"
            f"🆔 群组 ID：`{chat_id}`\n"
            "\n"
        )
        + contact_line,
        reply_to_message_id=message.message_id,
    )
    try:
        await r.set(cooldown_key, "1", ex=INACTIVE_PROMPT_COOLDOWN_SECONDS)
    except Exception:
        pass


async def _safe_record_usage_list(
    session: AsyncSession,
    l_repo: LLMRepository,
    chat_id: int,
    user_id: int | None,
    message_id: int,
    records: list[LLMCallUsage],
) -> None:
    """安全持久化本次问答的 Token 流水；DB 异常时回滚并告警，决不阻断回复发送"""
    if not records:
        return
    try:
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
        await session.commit()
    except Exception as exc:
        logger.warning("记录群聊问答积分流水异常 (chat=%s): %s", chat_id, exc)
        try:
            await session.rollback()
        except Exception:
            pass


async def _settle_usage_and_append_footer(
    session: AsyncSession,
    l_repo: LLMRepository,
    chat_id: int,
    user_id: int | None,
    message_id: int,
    timezone_str: str,
    daily_limit: float,
    reply_obj: Any,
    agt_svc: Any,
    clean_reply: str,
) -> str:
    """持久化本次问答的 Token 消耗流水，并返回附带积分尾巴的展示文本"""
    resp = (
        reply_obj
        if hasattr(reply_obj, "usage_records")
        else getattr(agt_svc, "last_response", None)
    )
    total_credits = float(getattr(resp, "total_credits", 0.0) or 0.0)
    records: list[LLMCallUsage] = list(getattr(resp, "usage_records", None) or [])
    total_tokens = int(
        getattr(resp, "total_tokens", 0)
        or (
            int(getattr(resp, "prompt_tokens", 0) or 0)
            + int(getattr(resp, "completion_tokens", 0) or 0)
        )
    )
    if total_tokens == 0 and records:
        total_tokens = sum(r.prompt_tokens + r.completion_tokens for r in records)

    await _safe_record_usage_list(
        session, l_repo, chat_id, user_id, message_id, records
    )

    try:
        raw_used = await l_repo.get_daily_quota_used(session, chat_id, timezone_str)
    except Exception as exc:
        logger.warning("查询群今日已用积分异常 (chat=%s): %s", chat_id, exc)
        raw_used = total_credits
    used_today = (
        float(raw_used) if isinstance(raw_used, (int, float)) else total_credits
    )
    used_today = max(used_today, total_credits)
    remaining = max(0.0, float(daily_limit) - used_today)
    return append_quota_footer(
        clean_reply,
        cost=total_credits,
        remaining=remaining,
        daily_limit=daily_limit,
        total_tokens=total_tokens,
    )


@chat_router.message(BotInvocationFilter())
@empty_query_short_circuit()
@rate_limit_and_lock()
async def handle_agent_chat(
    message: Message,
    session: AsyncSession,
    agent_service: AgentService | None = None,
    memory_service: MemoryService | None = None,
    chat_repo: ChatRepository | None = None,
    llm_repo: LLMRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """核心智能体问答处理器（空消息已被 @empty_query_short_circuit 拦截；已通过 @rate_limit_and_lock 守卫，进入函数时已获得信号量 permit 且在限流阈值内）

    触发条件：群聊中 /ask 命令、@机器人 或 直接回复机器人的发言；且群组 is_active 为 True
    """
    if message.chat.type not in ("group", "supergroup"):
        return

    bot: Bot = message.bot  # type: ignore
    chat_id = message.chat.id
    chat_title = message.chat.title or message.chat.full_name or "Telegram Chat"

    bot_info = await bot.get_me()
    bot_username = bot_info.username
    bot_name = bot_info.full_name or bot_info.username or "Memoflow"

    target_reply_info = extract_reply_info(message)
    target_reply_id = target_reply_info["message_id"] if target_reply_info else None

    user_query, image_data_url = await resolve_user_query_and_image(
        bot=bot,
        message=message,
        bot_username=bot_username,
        target_reply_info=target_reply_info,
    )

    # 消息附带了图片但下载失败时，直接回复提示，不调用 LLM 浪费 Token
    if extract_target_photo(message) is not None and not image_data_url:
        await safe_send_message(
            bot=bot,
            chat_id=chat_id,
            text="⚠️ 图片获取失败，请稍后重新发送图片重试。",
            reply_to_message_id=message.message_id,
        )
        return

    # 优先拦截群友针对机器人的明确负反馈（如“闭嘴/别吵/没问你”），触发自适应惩罚静默
    r = redis_client or get_redis_client()
    c_repo = chat_repo or default_chat_repo
    if await check_and_handle_negative_feedback(
        message=message,
        bot=bot,
        session=session,
        chat_repo=c_repo,
        redis_client=r,
        user_query=user_query,
        bot_id=bot_info.id,
    ):
        return

    if not user_query:
        return
    # 查询群组配置（通过仓储层）
    c_repo = chat_repo or default_chat_repo
    chat_record = await c_repo.get_chat(session, chat_id)

    timezone_str = chat_record.timezone if chat_record else "Asia/Shanghai"
    custom_system_prompt = chat_record.system_prompt if chat_record else None

    # 按群解析 LLM 配置：无配置行则继承全局；配置损坏/解密失败直接报错，不回退
    llm_cfg = None
    try:
        llm_cfg = await resolve_chat_llm_config(session, chat_id, c_repo)
    except LLMConfigError as exc:
        if agent_service is None or "非法类型" not in str(exc):
            await safe_send_message(
                bot=bot,
                chat_id=chat_id,
                text=f"⚠️ {exc}",
                reply_to_message_id=message.message_id,
            )
            return

    # 初始化领域服务
    mem_svc = memory_service or MemoryService()
    agt_svc = agent_service or AgentService(
        model=llm_cfg.model,
        api_key=llm_cfg.api_key,
        api_base=llm_cfg.api_base,
        reasoning_effort=llm_cfg.reasoning_effort,
        vision_service=llm_cfg.vision.service if llm_cfg.vision else None,
        vision_mode=llm_cfg.vision.mode if llm_cfg.vision else None,
        supports_vision=llm_cfg.supports_vision,
        pricing=llm_cfg.pricing,
    )
    is_custom_llm = bool(llm_cfg and llm_cfg.is_custom)

    # 递归装配工作记忆（最近流水 + 回复溯源树，剔除当前提问并透传 bot_id 精准区分角色）
    recent_context = await mem_svc.build_working_memory(
        session=session,
        chat_id=chat_id,
        reply_to_message_id=target_reply_id,
        current_message_id=message.message_id,
        timezone_str=timezone_str,
        bot_id=bot_info.id,
    )

    sender = message.from_user
    sender_name = (sender.full_name or sender.username or "Unknown") if sender else None
    sender_id = sender.id if sender else None
    raw_limit = getattr(chat_record, "agent_daily_limit", None) if chat_record else None
    daily_limit = (
        float(raw_limit)
        if isinstance(raw_limit, (int, float))
        else DEFAULT_DAILY_CREDITS_LIMIT
    )

    # 启动 Typing 异步保活任务
    typing_task = asyncio.create_task(_keep_typing_alive(bot, chat_id))

    l_repo = llm_repo or default_llm_repo
    try:
        try:
            reply_content = await agt_svc.chat(
                session=session,
                chat_id=chat_id,
                chat_title=chat_title,
                timezone_str=timezone_str,
                user_query=user_query,
                recent_context=recent_context,
                custom_system_prompt=custom_system_prompt,
                sender_name=sender_name,
                current_message_id=message.message_id,
                target_reply_info=target_reply_info,
                bot_name=bot_name,
                image_data_url=image_data_url,
            )
        except Exception as exc:
            # 若多轮中途某轮抛异常，仍将前序已完成的调用记录入账
            partial_resp = getattr(agt_svc, "last_response", None)
            partial_records = list(getattr(partial_resp, "usage_records", None) or [])
            if partial_records:
                await _safe_record_usage_list(
                    session,
                    l_repo,
                    chat_id,
                    sender_id,
                    message.message_id,
                    partial_records,
                )
            if isinstance(exc, litellm.AuthenticationError) and is_custom_llm:
                await safe_send_message(
                    bot=bot,
                    chat_id=chat_id,
                    text="⚠️ 本群 LLM 配置的 API Key 已失效（无效或欠费），问答已暂停，请联系超管检查配置。",
                    reply_to_message_id=message.message_id,
                )
                return
            raise

        # 解析消息占位符 (msg:12345) 为真实的 Telegram 消息跳转链接
        clean_reply = resolve_telegram_message_links(
            text=str(reply_content),
            chat_id=chat_id,
            chat_username=message.chat.username,
        )
        display_reply = await _settle_usage_and_append_footer(
            session=session,
            l_repo=l_repo,
            chat_id=chat_id,
            user_id=sender_id,
            message_id=message.message_id,
            timezone_str=timezone_str,
            daily_limit=daily_limit,
            reply_obj=reply_content,
            agt_svc=agt_svc,
            clean_reply=clean_reply,
        )

        sent_messages = await safe_send_message(
            bot=bot,
            chat_id=chat_id,
            text=display_reply,
            reply_to_message_id=message.message_id,
            parse_mode="HTML",
        )

        # 将机器人自身发送的消息推入统一的 Redis Stream 管道入库；
        # 存入文本统一用发送前原文：发送侧拼尾巴前会先 rstrip 正文（append_quota_footer），
        # 故此处对 rstrip 后的正文用与发送相同的分段器切开、与发送段逐段对应，
        # 保证无论回复长短存的都是 Markdown 原文（而非 Telegram 渲染后的纯文本），且不带积分尾巴。
        # 分段器前向贪心、尾巴只挂在发送文本末尾：发送段要么与原文段一一对应，
        # 要么尾巴自成一段多出一条——多出的段显式存空串（不能传 None 走 ingestion 剥离：
        # 独立成段的尾巴没有前置换行、剥离正则不命中，会把整行尾巴存进历史）。
        if sent_messages:
            r = redis_client or get_redis_client()
            source_chunks = split_message_text(clean_reply.rstrip())
            for idx, sent_msg in enumerate(sent_messages):
                await push_message_to_stream(
                    redis_client=r,
                    message=sent_msg,
                    is_self=True,
                    reply_to_message_id=message.message_id if idx == 0 else None,
                    text_override=source_chunks[idx] if idx < len(source_chunks) else "",
                )
    finally:
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass


@chat_router.message_reaction()
async def handle_message_reaction(
    event: MessageReactionUpdated,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
    message_repo: MessageRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """监听群聊消息 Reaction，针对点踩表情实施退避静默惩罚 (严格校验目标消息必须属于机器人自身)"""
    if event.chat.type not in ("group", "supergroup"):
        return

    # 1. 严格检查被 Reaction 的目标消息是否由机器人自身发出 (is_self=True)
    m_repo = message_repo or default_message_repo
    is_self_msg = await m_repo.is_message_from_self(
        session=session,
        chat_id=event.chat.id,
        message_id=event.message_id,
    )
    if not is_self_msg:
        # 群友互相点踩或点踩其他人的发言，绝不触发对机器人的静默惩罚
        return

    # 2. 检查新增表情中是否包含负向评价表情
    negative_emojis = {"👎", "💩", "🤮"}
    new_emojis = {r.emoji for r in event.new_reaction if hasattr(r, "emoji") and r.emoji}
    old_emojis = {r.emoji for r in event.old_reaction if hasattr(r, "emoji") and r.emoji}
    added_negative = (new_emojis - old_emojis) & negative_emojis

    if added_negative:
        r = redis_client or get_redis_client()
        state_mgr = ProactiveStateManager(r)
        await state_mgr.set_penalty(event.chat.id, penalty_seconds=14400)
        repo = chat_repo or default_chat_repo

        # 基于 7 天滑动窗口统计有效负反馈次数
        window_count = await state_mgr.record_negative_feedback(event.chat.id)
        await repo.update_proactive_config(
            session, chat_id=event.chat.id, proactive_negative_feedback_count=window_count
        )
        if window_count >= 3:
            await set_chat_proactive_config(
                r, session, event.chat.id, chat_repo=repo, proactive_enabled=False
            )
        await session.commit()
