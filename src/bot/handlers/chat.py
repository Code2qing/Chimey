import asyncio
import functools
import logging
from collections.abc import Callable
from typing import Any

import redis.asyncio as aioredis
from aiogram import Bot, Router
from aiogram.types import Message, MessageReactionUpdated

from src.bot.filters.invocation import BotInvocationFilter, BotInvokedInactiveFilter
from src.bot.handlers.chat_helpers import (
    INACTIVE_PROMPT_COOLDOWN_SECONDS,
    ChatAgentContext,
    apply_negative_feedback_penalty,
    clean_query_text,
    extract_invoking_message,
    extract_reply_info,
    has_added_negative_reaction,
    is_negative_feedback_reply,
    load_chat_agent_context,
    push_reply_chunks_to_stream,
    resolve_message_chat_locale,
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
from src.bot.utils.voice_delivery import (
    append_tts_notice,
    attach_tts_usage,
    deliver_voice_or_text,
    prepare_and_synthesize_tts,
)
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository, LLMRepository, MessageRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import llm_repo as default_llm_repo
from src.db.repositories import message_repo as default_message_repo
from src.db.session import SessionFactory
from src.i18n import extract_telegram_language_code, t
from src.services.agent import agent_service
from src.services.agent_types import extract_partial_usage_records
from src.services.global_config import get_global_config
from src.services.llm import LLMAuthError
from src.services.user_memory.constants import mode_is_enabled
from src.services.user_memory.service import TurnMemoryContext

logger = logging.getLogger("chimey.chat")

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
    locale = await resolve_message_chat_locale(redis_client, message, session_factory)
    window_count = await apply_negative_feedback_penalty(
        session_factory, chat_repo, redis_client, chat_id
    )
    if window_count >= 3:
        notice = t("chat.neg_feedback_disabled", locale)
    else:
        notice = t("chat.neg_feedback_cooldown", locale, count=window_count)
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
            bot_username = (await bot.me()).username
            user_query = clean_query_text(message.text or message.caption or "", bot_username)
            photo_list = getattr(message, "photo", None)
            if user_query or extract_reply_info(message) or (isinstance(photo_list, list) and bool(photo_list)):
                return await func(*args, **kwargs)
            user_id = message.from_user.id if message.from_user else 0
            if await should_send_empty_usage(kwargs.get("redis_client"), message.chat.id, user_id):
                locale = await resolve_message_chat_locale(
                    kwargs.get("redis_client"),
                    message,
                    kwargs.get("session_factory"),
                )
                await safe_send_message(
                    bot,
                    message.chat.id,
                    t("chat.usage_help", locale),
                    reply_to_message_id=message.message_id,
                )
            return None

        return wrapper

    return decorator


async def resolve_user_query_and_image(
    bot: Bot,
    message: Message,
    bot_username: str | None,
    quoted_message_info: dict[str, Any] | None,
    *,
    locale: str | None = None,
) -> tuple[str, str | None]:
    """提取经过清理的用户提问文本，并按需提取图片 Base64 Data URL"""
    raw_text = message.text or message.caption or ""
    query = clean_query_text(raw_text, bot_username)
    image_data_url = await extract_and_download_photo(bot, message)
    if not query:
        if image_data_url:
            query = t("chat.default_photo_query", locale)
        elif quoted_message_info:
            query = t("chat.default_reply_query", locale)
    return query, image_data_url


async def _acquire_inactive_prompt_lock(
    r: aioredis.Redis, cooldown_key: str
) -> tuple[bool, bool]:
    """原子抢占未激活群提示冷却锁，返回 (是否允许发送, 是否实际持锁)。"""
    try:
        acquired = bool(
            await r.set(cooldown_key, "1", ex=INACTIVE_PROMPT_COOLDOWN_SECONDS, nx=True)
        )
        return acquired, acquired
    except Exception:
        return True, False


async def _release_inactive_prompt_lock(r: aioredis.Redis, cooldown_key: str) -> None:
    """发送提示异常时尽力释放冷却锁。"""
    try:
        await r.delete(cooldown_key)
    except Exception:
        pass


@chat_router.message(BotInvokedInactiveFilter())
async def handle_inactive_group_prompt(
    message: Message,
    bot: Bot,
    redis_client: aioredis.Redis | None = None,
    session_factory: SessionFactory | None = None,
) -> None:
    """非激活群组被呼叫时的友好提示（与 handle_agent_chat 互斥，按群原子冷却防刷）。"""
    r = redis_client or get_redis_client()
    chat_id = message.chat.id
    cooldown_key = f"tg:chat:{chat_id}:inactive_prompt"
    allowed, lock_held = await _acquire_inactive_prompt_lock(r, cooldown_key)
    if not allowed:
        return
    locale = await resolve_message_chat_locale(r, message, session_factory)
    admin = (get_global_config().inactive_prompt_admin_username or "").strip()
    if admin:
        admin_handle = admin if admin.startswith("@") else f"@{admin}"
        contact_line = t(
            "chat.inactive_contact_admin",
            locale,
            admin_handle=admin_handle,
            chat_id=chat_id,
        )
    else:
        contact_line = t("chat.inactive_contact_generic", locale, chat_id=chat_id)
    text = t("chat.inactive_header", locale, chat_id=chat_id) + contact_line
    try:
        await safe_send_message(
            bot=bot, chat_id=chat_id, text=text, reply_to_message_id=message.message_id
        )
    except Exception:
        if lock_held:
            await _release_inactive_prompt_lock(r, cooldown_key)
        raise


async def _handle_agent_turn_exception(
    exc: Exception,
    session_factory: SessionFactory,
    l_repo: LLMRepository,
    bot: Bot,
    message: Message,
    is_custom_llm: bool,
    locale: str | None = None,
) -> None:
    """Agent 对话失败时落账部分用量，并在自定义 Key 失效时发群通知。"""
    partial_records = extract_partial_usage_records(exc)
    sender_id = message.from_user.id if message.from_user else None
    await safe_record_usage_list(
        session_factory, l_repo, message.chat.id, sender_id, message.message_id, partial_records
    )
    if isinstance(exc, LLMAuthError) and is_custom_llm:
        await safe_send_message(
            bot=bot,
            chat_id=message.chat.id,
            text=t("chat.custom_llm_auth_error", locale),
            reply_to_message_id=message.message_id,
        )
        return
    raise exc


async def _run_agent_chat_turn(
    session_factory: SessionFactory,
    l_repo: LLMRepository,
    bot: Bot,
    message: Message,
    ctx: ChatAgentContext,
    user_query: str,
    quoted_message_info: dict[str, Any] | None,
    bot_name: str,
    image_data_url: str | None,
) -> Any | None:
    """执行 Agent 对话并在出错时转交异常处理。"""
    chat_title = message.chat.title or message.chat.full_name or "Telegram Chat"
    sender = message.from_user
    sender_name = (sender.full_name or sender.username or "Unknown") if sender else None
    try:
        chat_kwargs: dict[str, Any] = {
            "session_factory": session_factory,
            "chat_id": message.chat.id,
            "chat_title": chat_title,
            "timezone_str": ctx.timezone_str,
            "user_query": user_query,
            "recent_context": ctx.recent_context,
            "llm_config": ctx.llm_cfg,
            "custom_system_prompt": ctx.custom_system_prompt,
            "sender_name": sender_name,
            "current_message_id": message.message_id,
            "quoted_message_info": quoted_message_info,
            "bot_name": bot_name,
            "image_data_url": image_data_url,
        }
        if ctx.tts_cfg is not None:
            chat_kwargs["tts_config"] = ctx.tts_cfg
        if ctx.max_iterations is not None:
            chat_kwargs["max_iterations"] = ctx.max_iterations
        if ctx.locale:
            chat_kwargs["chat_language"] = ctx.locale
        sender_uid = getattr(sender, "id", None) if sender else None
        valid_sender_uid = (
            sender_uid if isinstance(sender_uid, int) and not isinstance(sender_uid, bool) else None
        )
        if ctx.group_memory_block:
            chat_kwargs["group_memory_block"] = ctx.group_memory_block
        if ctx.user_memory_block:
            chat_kwargs["user_memory_block"] = ctx.user_memory_block
        if mode_is_enabled(ctx.user_memory_mode):
            if valid_sender_uid is not None:
                chat_kwargs["sender_user_id"] = valid_sender_uid
            chat_kwargs["turn_memory_context"] = TurnMemoryContext(
                chat_id=message.chat.id,
                chat_memory_mode=ctx.user_memory_mode,
                max_items=ctx.user_memory_max_items,
                sender_user_id=valid_sender_uid,
                current_message_id=message.message_id,
                current_message_time=getattr(message, "date", None),
                allow_write=True,
            )
        return await agent_service.chat(**chat_kwargs)
    except Exception as exc:
        await _handle_agent_turn_exception(
            exc, session_factory, l_repo, bot, message, ctx.llm_cfg.is_custom, locale=ctx.locale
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
) -> None:
    """按需合成语音、落账结算积分尾巴、发送群消息并将干净原文分段回推 Redis Stream。"""
    chat_id = message.chat.id
    sender_id = message.from_user.id if message.from_user else None
    delivery = await prepare_and_synthesize_tts(
        bot=bot,
        action_chat_id=chat_id,
        raw_reply=str(reply_content),
        tts_config=ctx.tts_cfg,
        scene="tts",
        source_chat_id=chat_id,
        locale=ctx.locale,
    )
    attach_tts_usage(reply_content, delivery.usage)
    clean_reply = resolve_telegram_message_links(
        text=delivery.clean_text, chat_id=chat_id, chat_username=message.chat.username
    )
    visible_reply = append_tts_notice(clean_reply, delivery.notice)
    display_reply = await settle_usage_and_append_footer(
        session_factory, l_repo, chat_id, sender_id, message.message_id,
        ctx.timezone_str, ctx.daily_limit, reply_content, visible_reply,
        locale=ctx.locale,
    )
    text_messages = await deliver_voice_or_text(
        bot=bot,
        chat_id=chat_id,
        display_text=display_reply,
        delivery=delivery,
        reply_to_message_id=message.message_id,
        parse_mode="HTML",
        fallback_sender=safe_send_message,
    )
    if text_messages:
        await push_reply_chunks_to_stream(
            r,
            message.message_id,
            text_messages,
            split_message_text(clean_reply.rstrip()),
            bot_id=getattr(bot, "id", None),
        )


async def _invoke_and_reply_agent(
    bot: Bot,
    message: Message,
    session_factory: SessionFactory,
    c_repo: ChatRepository,
    l_repo: LLMRepository,
    r: aioredis.Redis,
    user_query: str,
    quoted_message_info: dict[str, Any] | None,
    bot_info: Any,
    image_data_url: str | None,
) -> None:
    """短读加载上下文后启动 typing 并完成 Agent 调用、记账与回复发送。"""
    quoted_message_id = quoted_message_info["message_id"] if quoted_message_info else None
    sender = message.from_user
    s_uid = getattr(sender, "id", None) if sender else None
    sender_info = (
        (s_uid, sender.full_name or sender.username or "Unknown")
        if isinstance(s_uid, int) and not isinstance(s_uid, bool)
        else None
    )
    r_user = getattr(getattr(message, "reply_to_message", None), "from_user", None)
    q_uid = getattr(r_user, "id", None) if r_user else None
    q_is_bot = bool(getattr(r_user, "is_bot", False)) if r_user else False
    quoted_info = (
        (q_uid, str(quoted_message_info.get("speaker") or "Member"))
        if quoted_message_info
        and isinstance(q_uid, int)
        and not isinstance(q_uid, bool)
        and not q_is_bot
        else None
    )
    ctx, err_text = await load_chat_agent_context(
        session_factory,
        c_repo,
        message.chat.id,
        message.message_id,
        quoted_message_id,
        bot_info.id,
        client_language_code=extract_telegram_language_code(message),
        sender_info=sender_info,
        quoted_info=quoted_info,
    )
    if ctx is None:
        if err_text:
            await safe_send_message(bot=bot, chat_id=message.chat.id, text=err_text, reply_to_message_id=message.message_id)
        return
    bot_name = bot_info.full_name or bot_info.username or "Chimey"
    typing_task = asyncio.create_task(_keep_typing_alive(bot, message.chat.id))
    try:
        reply_content = await _run_agent_chat_turn(
            session_factory, l_repo, bot, message, ctx,
            user_query, quoted_message_info, bot_name, image_data_url,
        )
    finally:
        await _stop_typing_task(typing_task)
    if reply_content is not None:
        await _send_and_stream_reply(bot, message, session_factory, l_repo, r, ctx, reply_content)


@chat_router.message(BotInvocationFilter())
@empty_query_short_circuit()
@rate_limit_and_lock()
async def handle_agent_chat(
    message: Message,
    session_factory: SessionFactory,
    redis_client: aioredis.Redis,
    chat_repo: ChatRepository = default_chat_repo,
    llm_repo: LLMRepository = default_llm_repo,
) -> None:
    """核心智能体问答处理器（短事务读配置/记忆、短事务写账本，不持有长连接跨 LLM/HTTP）"""
    if message.chat.type not in ("group", "supergroup"):
        return
    bot: Bot = message.bot  # type: ignore
    bot_info = await bot.me()
    locale = await resolve_message_chat_locale(redis_client, message, session_factory)
    quoted_message_info = extract_reply_info(message)
    user_query, image_data_url = await resolve_user_query_and_image(
        bot, message, bot_info.username, quoted_message_info, locale=locale
    )
    if extract_target_photo(message) is not None and not image_data_url:
        await safe_send_message(
            bot=bot,
            chat_id=message.chat.id,
            text=t("chat.image_fetch_failed", locale),
            reply_to_message_id=message.message_id,
        )
        return
    if await check_and_handle_negative_feedback(message, bot, session_factory, chat_repo, redis_client, user_query, bot_info.id):
        return
    if not user_query:
        return
    await _invoke_and_reply_agent(
        bot, message, session_factory, chat_repo, llm_repo, redis_client,
        user_query, quoted_message_info, bot_info, image_data_url,
    )


def _resolve_reaction_actor_key(event: MessageReactionUpdated) -> str:
    """提取点踩主体标识（兼容普通用户与匿名管理员/频道身份）。"""
    actor = getattr(event, "user", None)
    uid = getattr(actor, "id", None)
    if isinstance(uid, int) and not isinstance(uid, bool):
        return f"u:{uid}"
    actor_chat = getattr(event, "actor_chat", None)
    cid = getattr(actor_chat, "id", None)
    if isinstance(cid, int) and not isinstance(cid, bool):
        return f"c:{cid}"
    return "anon:0"


async def _claim_negative_reaction_dedupe(
    r: aioredis.Redis, event: MessageReactionUpdated
) -> bool:
    """多 Bot 同群收到同一条点踩 Reaction 时原子去重，避免一次点踩重复扣罚。"""
    actor_key = _resolve_reaction_actor_key(event)
    dedupe_key = f"tg:proactive:neg_react:{event.chat.id}:{event.message_id}:{actor_key}"
    try:
        return bool(await r.set(dedupe_key, "1", ex=30, nx=True))
    except Exception:
        return True


@chat_router.message_reaction()
async def handle_message_reaction(
    event: MessageReactionUpdated,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    message_repo: MessageRepository = default_message_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """监听群聊消息 Reaction，针对点踩表情实施退避静默惩罚 (严格校验目标消息属于机器人自身)"""
    if event.chat.type not in ("group", "supergroup"):
        return
    if not has_added_negative_reaction(event):
        return
    async with session_factory() as session:
        is_self_msg = await message_repo.is_message_from_self(
            session=session, chat_id=event.chat.id, message_id=event.message_id
        )
    if not is_self_msg:
        return
    r = redis_client or get_redis_client()
    if not await _claim_negative_reaction_dedupe(r, event):
        return
    await apply_negative_feedback_penalty(session_factory, chat_repo, r, event.chat.id)
