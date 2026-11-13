import asyncio
import functools
import logging
from collections.abc import Callable
from typing import Any

import litellm
import redis.asyncio as aioredis
from aiogram import Bot, Router
from aiogram.types import Message, MessageReactionUpdated

from src.bot.filters.invocation import BotInvocationFilter, BotInvokedInactiveFilter
from src.bot.handlers.chat_helpers import (
    AGENT_USAGE_TEXT,
    INACTIVE_PROMPT_COOLDOWN_SECONDS,
    ChatAgentContext,
    apply_negative_feedback_penalty,
    build_agent_service,
    clean_query_text,
    extract_invoking_message,
    extract_reply_info,
    has_added_negative_reaction,
    is_negative_feedback_reply,
    load_chat_agent_context,
    push_reply_chunks_to_stream,
    safe_record_usage_list,
    settle_usage_and_append_footer,
    should_send_empty_usage,
)
from src.bot.utils.media import extract_and_download_photo, extract_target_photo
from src.bot.utils.sender import (
    resolve_telegram_message_links,
    safe_send_message,
    split_message_text,
)
from src.bot.utils.throttler import rate_limit_and_lock
from src.bot.utils.typing import (
    keep_typing_alive as _keep_typing_alive,
)
from src.bot.utils.typing import (
    stop_typing_task as _stop_typing_task,
)
from src.config import settings
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository, LLMRepository, MessageRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import llm_repo as default_llm_repo
from src.db.repositories import message_repo as default_message_repo
from src.db.session import SessionFactory
from src.services.agent import AgentService
from src.services.agent_types import extract_partial_usage_records
from src.services.memory import MemoryService

logger = logging.getLogger("memoflow.chat")

chat_router = Router(name="chat_router")


async def check_and_handle_negative_feedback(
    message: Message,
    bot: Bot,
    session_factory: SessionFactory,
    chat_repo: ChatRepository,
    redis_client: aioredis.Redis,
    user_query: str,
    bot_id: int,
) -> bool:
    """检查并处理群友针对机器人的明确负反馈（如“闭嘴/别吵”），若命中则实施自适应惩罚静默并返回 True"""
    if not is_negative_feedback_reply(message, user_query, bot_id):
        return False
    chat_id = message.chat.id
    window_count = await apply_negative_feedback_penalty(
        session_factory, chat_repo, redis_client, chat_id
    )
    if window_count >= 3:
        notice = (
            "🤐 已为您保持安静。由于 7 天内多次收到负向反馈，我将停止在本群主动发言。\n"
            "管理员可随时在私聊中使用 `/set_proactive` 指令重新开启。"
        )
    else:
        notice = f"🤐 已为您保持安静，4 小时内我将不会再主动发言 (7天内负反馈累计: {window_count}/3)。"
    await safe_send_message(
        bot=bot, chat_id=chat_id, text=notice, reply_to_message_id=message.message_id, parse_mode="HTML"
    )
    return True


def empty_query_short_circuit():
    """空消息短路装饰器（必须位于 @rate_limit_and_lock 外层）。"""

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            message = extract_invoking_message(args, kwargs)
            if message is None:
                return await func(*args, **kwargs)
            bot: Bot = message.bot  # type: ignore
            bot_username = (await bot.get_me()).username
            user_query = clean_query_text(message.text or message.caption or "", bot_username)
            photo_list = getattr(message, "photo", None)
            if user_query or extract_reply_info(message) or (isinstance(photo_list, list) and bool(photo_list)):
                return await func(*args, **kwargs)
            user_id = message.from_user.id if message.from_user else 0
            if await should_send_empty_usage(kwargs.get("redis_client"), message.chat.id, user_id):
                await safe_send_message(
                    bot, message.chat.id, AGENT_USAGE_TEXT, reply_to_message_id=message.message_id
                )
            return None

        return wrapper

    return decorator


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
    """非激活群组被呼叫时的友好提示（与 handle_agent_chat 互斥，按群冷却防刷）。"""
    r = redis_client or get_redis_client()
    chat_id = message.chat.id
    cooldown_key = f"tg:chat:{chat_id}:inactive_prompt"
    try:
        if await r.get(cooldown_key):
            return
    except Exception:
        pass
    admin = (settings.INACTIVE_PROMPT_ADMIN_USERNAME or "").strip()
    contact_line = (
        f"请联系 BOT 管理员 {admin if admin.startswith('@') else f'@{admin}'} 激活本群后再试～"
        if admin
        else "请联系 BOT 管理员激活本群后再试～"
    )
    await safe_send_message(
        bot=bot,
        chat_id=chat_id,
        text=(
            "👋 您好！我是 **Memoflow**\n\n"
            "❗️本群尚未激活，我不会对任何消息进行回复，也不会存储索引本群消息\n\n"
            f"🆔 群组 ID：`{chat_id}`\n\n"
        )
        + contact_line,
        reply_to_message_id=message.message_id,
    )
    try:
        await r.set(cooldown_key, "1", ex=INACTIVE_PROMPT_COOLDOWN_SECONDS)
    except Exception:
        pass


async def _handle_agent_turn_exception(
    exc: Exception,
    agt_svc: AgentService,
    session_factory: SessionFactory,
    l_repo: LLMRepository,
    bot: Bot,
    message: Message,
    is_custom_llm: bool,
) -> None:
    """Agent 对话失败时落账部分用量，并在自定义 Key 失效时发群通知。"""
    partial_records = extract_partial_usage_records(exc, agt_svc)
    sender_id = message.from_user.id if message.from_user else None
    await safe_record_usage_list(
        session_factory, l_repo, message.chat.id, sender_id, message.message_id, partial_records
    )
    if isinstance(exc, litellm.AuthenticationError) and is_custom_llm:
        await safe_send_message(
            bot=bot,
            chat_id=message.chat.id,
            text="⚠️ 本群 LLM 配置的 API Key 已失效（无效或欠费），问答已暂停，请联系超管检查配置。",
            reply_to_message_id=message.message_id,
        )
        return
    raise exc


async def _run_agent_chat_turn(
    agt_svc: AgentService,
    session_factory: SessionFactory,
    l_repo: LLMRepository,
    bot: Bot,
    message: Message,
    ctx: ChatAgentContext,
    user_query: str,
    target_reply_info: dict[str, Any] | None,
    bot_name: str,
    image_data_url: str | None,
    is_custom_llm: bool,
) -> Any | None:
    """执行 Agent 对话并在出错时转交异常处理。"""
    chat_title = message.chat.title or message.chat.full_name or "Telegram Chat"
    sender = message.from_user
    sender_name = (sender.full_name or sender.username or "Unknown") if sender else None
    try:
        return await agt_svc.chat(
            session_factory=session_factory,
            chat_id=message.chat.id,
            chat_title=chat_title,
            timezone_str=ctx.timezone_str,
            user_query=user_query,
            recent_context=ctx.recent_context,
            custom_system_prompt=ctx.custom_system_prompt,
            sender_name=sender_name,
            current_message_id=message.message_id,
            target_reply_info=target_reply_info,
            bot_name=bot_name,
            image_data_url=image_data_url,
        )
    except Exception as exc:
        await _handle_agent_turn_exception(
            exc, agt_svc, session_factory, l_repo, bot, message, is_custom_llm
        )
        return None


async def _send_and_stream_reply(
    bot: Bot,
    message: Message,
    session_factory: SessionFactory,
    l_repo: LLMRepository,
    r: aioredis.Redis,
    ctx: ChatAgentContext,
    reply_content: Any,
    agt_svc: AgentService,
) -> None:
    """落账结算积分尾巴、发送群消息并将原文分段回推 Redis Stream。"""
    chat_id = message.chat.id
    sender_id = message.from_user.id if message.from_user else None
    clean_reply = resolve_telegram_message_links(
        text=str(reply_content), chat_id=chat_id, chat_username=message.chat.username
    )
    display_reply = await settle_usage_and_append_footer(
        session_factory, l_repo, chat_id, sender_id, message.message_id,
        ctx.timezone_str, ctx.daily_limit, reply_content, agt_svc, clean_reply,
    )
    sent_messages = await safe_send_message(
        bot=bot, chat_id=chat_id, text=display_reply, reply_to_message_id=message.message_id, parse_mode="HTML"
    )
    if sent_messages:
        await push_reply_chunks_to_stream(
            r, message.message_id, sent_messages, split_message_text(clean_reply.rstrip())
        )


async def _invoke_and_reply_agent(
    bot: Bot,
    message: Message,
    session_factory: SessionFactory,
    c_repo: ChatRepository,
    l_repo: LLMRepository,
    r: aioredis.Redis,
    agent_service: AgentService | None,
    memory_service: MemoryService,
    user_query: str,
    target_reply_info: dict[str, Any] | None,
    bot_info: Any,
    image_data_url: str | None,
) -> None:
    """短读加载上下文后启动 typing 并完成 Agent 调用、记账与回复发送。"""
    target_reply_id = target_reply_info["message_id"] if target_reply_info else None
    ctx, err_text = await load_chat_agent_context(
        session_factory,
        c_repo,
        memory_service,
        message.chat.id,
        message.message_id,
        target_reply_id,
        bot_info.id,
        agent_service is not None,
    )
    if ctx is None:
        if err_text:
            await safe_send_message(bot=bot, chat_id=message.chat.id, text=err_text, reply_to_message_id=message.message_id)
        return
    agt_svc, is_custom_llm = build_agent_service(agent_service, ctx.llm_cfg)
    bot_name = bot_info.full_name or bot_info.username or "Memoflow"
    typing_task = asyncio.create_task(_keep_typing_alive(bot, message.chat.id))
    try:
        reply_content = await _run_agent_chat_turn(
            agt_svc, session_factory, l_repo, bot, message, ctx,
            user_query, target_reply_info, bot_name, image_data_url, is_custom_llm,
        )
        if reply_content is not None:
            await _send_and_stream_reply(bot, message, session_factory, l_repo, r, ctx, reply_content, agt_svc)
    finally:
        await _stop_typing_task(typing_task)


@chat_router.message(BotInvocationFilter())
@empty_query_short_circuit()
@rate_limit_and_lock()
async def handle_agent_chat(
    message: Message,
    session_factory: SessionFactory,
    agent_service: AgentService | None = None,
    memory_service: MemoryService | None = None,
    chat_repo: ChatRepository | None = None,
    llm_repo: LLMRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """核心智能体问答处理器（短事务读配置/记忆、短事务写账本，不持有长连接跨 LLM/HTTP）"""
    if message.chat.type not in ("group", "supergroup"):
        return
    bot: Bot = message.bot  # type: ignore
    bot_info = await bot.get_me()
    target_reply_info = extract_reply_info(message)
    user_query, image_data_url = await resolve_user_query_and_image(
        bot, message, bot_info.username, target_reply_info
    )
    if extract_target_photo(message) is not None and not image_data_url:
        await safe_send_message(
            bot=bot,
            chat_id=message.chat.id,
            text="⚠️ 图片获取失败，请稍后重新发送图片重试。",
            reply_to_message_id=message.message_id,
        )
        return
    r = redis_client or get_redis_client()
    c_repo = chat_repo or default_chat_repo
    if await check_and_handle_negative_feedback(message, bot, session_factory, c_repo, r, user_query, bot_info.id):
        return
    if not user_query:
        return
    await _invoke_and_reply_agent(
        bot, message, session_factory, c_repo, llm_repo or default_llm_repo, r,
        agent_service, memory_service or MemoryService(), user_query, target_reply_info, bot_info, image_data_url,
    )


@chat_router.message_reaction()
async def handle_message_reaction(
    event: MessageReactionUpdated,
    session_factory: SessionFactory,
    chat_repo: ChatRepository | None = None,
    message_repo: MessageRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """监听群聊消息 Reaction，针对点踩表情实施退避静默惩罚 (严格校验目标消息属于机器人自身)"""
    if event.chat.type not in ("group", "supergroup"):
        return
    if not has_added_negative_reaction(event):
        return
    m_repo = message_repo or default_message_repo
    async with session_factory() as session:
        is_self_msg = await m_repo.is_message_from_self(
            session=session, chat_id=event.chat.id, message_id=event.message_id
        )
    if not is_self_msg:
        return
    r = redis_client or get_redis_client()
    await apply_negative_feedback_penalty(session_factory, chat_repo or default_chat_repo, r, event.chat.id)
