"""管理员控制台入口命令：/start、/chat、/exit、/cancel。

命令处理器统一注册在文本输入型 FSM 处理器之前，
避免输入过程中误发的命令被当成输入文本吞掉。
"""

import redis.asyncio as aioredis
from aiogram import F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.handlers.user_memory import (
    open_user_memory_dm_panel,
    parse_memory_deeplink_chat_id,
)
from src.bot.manager import bot_manager
from src.bot.states import AdminProxyChatState
from src.bot.utils.chat_status import (
    invalidate_chat_proactive_config,
    set_chat_active,
    sync_redis_cache_value,
)
from src.bot.utils.sender import safe_send_message
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, resolve_user_locale, t

from .keyboards import (
    _build_proxy_chat_keyboard,
    _build_root_keyboard,
    _load_root_overview,
    _render_root_text,
)
from .utils import _send_panel_message


@admin_router.message(Command("start"), SuperAdminFilter())
async def cmd_admin_start(
    message: Message,
    state: FSMContext,
    command: CommandObject | None = None,
    session_factory: SessionFactory | None = None,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    # 打开控制台即视为离开其他流程，清理可能残留的文本输入/代理会话状态
    await state.clear()
    raw_args = command.args if command is not None else (
        (message.text or "").split(None, 1)[1] if len((message.text or "").split(None, 1)) > 1 else None
    )
    mem_chat_id = parse_memory_deeplink_chat_id(raw_args)
    if mem_chat_id is not None and session_factory is not None:
        await open_user_memory_dm_panel(
            message, mem_chat_id, session_factory, chat_repo=chat_repo
        )
        return
    total_chats, active_chats, active_bots, has_main_model = await _load_root_overview(
        session_factory, chat_repo=chat_repo
    )
    cmd_start_locale = resolve_admin_locale(message)
    text = _render_root_text(
        total_chats,
        active_chats,
        active_bots,
        has_main_model=has_main_model,
        locale=cmd_start_locale,
    )
    await _send_panel_message(
        message.bot,
        message.chat.id,
        text,
        reply_markup=_build_root_keyboard(locale=cmd_start_locale),
        is_html=True,
    )


@admin_router.message(Command("start"), F.chat.type == "private")
async def cmd_user_start(
    message: Message,
    command: CommandObject | None = None,
    session_factory: SessionFactory | None = None,
) -> None:
    raw_args = command.args if command is not None else (
        (message.text or "").split(None, 1)[1] if len((message.text or "").split(None, 1)) > 1 else None
    )
    mem_chat_id = parse_memory_deeplink_chat_id(raw_args)
    if mem_chat_id is not None and session_factory is not None:
        await open_user_memory_dm_panel(message, mem_chat_id, session_factory)
        return
    bot = message.bot
    locale = resolve_user_locale(message)
    text = t("start.user.welcome", locale)
    await _send_panel_message(
        bot,
        message.chat.id,
        text,
        is_html=True,
        reply_to_message_id=message.message_id,
    )


@admin_router.message(Command("cancel"), SuperAdminFilter(), F.chat.type == "private")
async def cmd_cancel_input(message: Message, state: FSMContext) -> None:
    """取消任何进行中的面板文本输入 / 代理会话，回到干净状态"""
    bot = message.bot
    locale = resolve_admin_locale(message)
    current = await state.get_state()
    await state.clear()
    key = "entry.cancel.done" if current else "entry.cancel.idle"
    await safe_send_message(
        bot,
        message.chat.id,
        t(key, locale),
        reply_to_message_id=message.message_id,
        parse_mode=None,
    )


async def _is_candidate_in_group(candidate, chat_id: int) -> bool:
    """校验跨 Bot 探测到的候选 Bot 确实仍在目标群内（非 left/kicked）。"""
    bot_id = getattr(candidate, "id", None)
    if not isinstance(bot_id, int) or isinstance(bot_id, bool):
        return True
    try:
        member = await candidate.get_chat_member(chat_id, bot_id)
    except (TelegramBadRequest, TelegramForbiddenError):
        return False
    return getattr(member, "status", None) not in ("left", "kicked")


async def _probe_group_across_bots(primary_bot, chat_id: int) -> tuple[object | None, int | None]:
    """优先用当前私聊 Bot 探测目标群组；失败时遍历其余在线 Bot，返回 (tg_chat, 命中的跨 Bot ID)。"""
    candidates = [primary_bot]
    for b in bot_manager.get_all_bots():
        if b is not primary_bot and getattr(b, "id", None) != getattr(primary_bot, "id", None):
            candidates.append(b)
    for idx, candidate in enumerate(candidates):
        try:
            tg_chat = await candidate.get_chat(chat_id)
        except (TelegramBadRequest, TelegramForbiddenError):
            continue
        chat_type = getattr(tg_chat, "type", None)
        if isinstance(chat_type, str) and chat_type not in ("group", "supergroup"):
            continue
        if idx > 0 and not await _is_candidate_in_group(candidate, chat_id):
            continue
        matched_other_id = getattr(candidate, "id", None) if idx > 0 else None
        return tg_chat, matched_other_id
    return None, None


async def _activate_and_bind_if_needed(
    redis_client: aioredis.Redis,
    session_factory: SessionFactory,
    chat_id: int,
    title: str,
    candidate_bot_id: int,
    chat_repo: ChatRepository = default_chat_repo,
) -> bool:
    """单事务激活群组并在未绑定或原绑定已下线时原子绑定候选 Bot；返回是否写入了新绑定。"""
    async with session_factory.begin() as session:
        existing = await chat_repo.get_chat(session, chat_id)
        existing_bot_id = getattr(existing, "bot_id", None) if existing is not None else None
        should_bind = existing_bot_id is None or not bot_manager.is_bot_active(existing_bot_id)
        await chat_repo.update_is_active(session, chat_id=chat_id, is_active=True, title=title)
        if should_bind:
            await chat_repo.update_bot_id(
                session, chat_id=chat_id, bot_id=candidate_bot_id, title=title
            )
    if should_bind:
        await sync_redis_cache_value(redis_client, f"tg:chat:{chat_id}:bot_id", str(candidate_bot_id))
    await sync_redis_cache_value(redis_client, f"tg:chat:{chat_id}:is_active", "1")
    await invalidate_chat_proactive_config(redis_client, chat_id)
    return should_bind


async def _resolve_activate_target(
    message: Message, command: CommandObject, locale: str
) -> tuple[int, str, int | None] | None:
    """解析 /activate 参数并向在线 Bot 拉取群信息；失败时直接回复并返回 None。"""
    bot = message.bot
    raw = (command.args or "").strip().split()
    if not raw:
        await safe_send_message(
            bot,
            message.chat.id,
            t("entry.activate.usage", locale),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return None
    try:
        chat_id = int(raw[0])
    except ValueError:
        await safe_send_message(
            bot,
            message.chat.id,
            t("entry.activate.invalid_id", locale),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return None
    chat, matched_other_bot_id = await _probe_group_across_bots(bot, chat_id)
    if chat is None:
        await safe_send_message(
            bot,
            message.chat.id,
            t("entry.activate.not_found", locale),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return None
    return chat_id, getattr(chat, "title", None) or "Telegram Group", matched_other_bot_id


@admin_router.message(Command("activate"), SuperAdminFilter(), F.chat.type == "private")
async def cmd_activate_group(
    message: Message,
    command: CommandObject,
    session_factory: SessionFactory,
    redis_client: aioredis.Redis | None = None,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """私聊激活指定群组：/activate <chat_id>（自动跨在线 Bot 查找所在群，且不覆盖已有在线绑定）。"""
    locale = resolve_admin_locale(message)
    resolved = await _resolve_activate_target(message, command, locale)
    if resolved is None:
        return
    chat_id, title, matched_other_bot_id = resolved
    r = redis_client or get_redis_client()
    bot_hint = ""
    if isinstance(matched_other_bot_id, int) and not isinstance(matched_other_bot_id, bool):
        bound = await _activate_and_bind_if_needed(
            r, session_factory, chat_id, title, matched_other_bot_id, chat_repo=chat_repo
        )
        if bound:
            bot_hint = t(
                "entry.activate.bot_bound",
                locale,
                label=bot_manager.format_bot_label(matched_other_bot_id, locale=locale),
            )
    else:
        await set_chat_active(r, session_factory, chat_id, True, title=title, chat_repo=chat_repo)
    await safe_send_message(
        message.bot,
        message.chat.id,
        t("entry.activate.success", locale, title=title, chat_id=chat_id, bot_hint=bot_hint),
        reply_to_message_id=message.message_id,
        parse_mode=None,
    )


@admin_router.message(Command("chat"), SuperAdminFilter(), F.chat.type == "private")
async def cmd_proxy_chat(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """在私聊中发起指定群组的代理问答会话（基于 FSM 有限状态机）"""
    bot = message.bot
    locale = resolve_admin_locale(message)
    async with session_factory() as session:
        chats = await chat_repo.list_all_chats(session)
        kb = _build_proxy_chat_keyboard(chats, locale=locale) if chats else None
    if not kb:
        await safe_send_message(
            bot,
            message.chat.id,
            t("entry.chat.no_groups", locale),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    await state.clear()
    await _send_panel_message(
        bot,
        message.chat.id,
        t("entry.chat.select_prompt", locale),
        reply_markup=kb,
        is_html=True,
    )


@admin_router.message(Command("exit"), SuperAdminFilter(), F.chat.type == "private")
async def cmd_exit_proxy(
    message: Message,
    state: FSMContext,
) -> None:
    """通过 /exit 命令退出群组代理对话模式"""
    bot = message.bot
    locale = resolve_admin_locale(message)
    current_state = await state.get_state()
    if current_state != AdminProxyChatState.chatting:
        await safe_send_message(
            bot,
            message.chat.id,
            t("entry.exit.not_in_proxy", locale),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return

    data = await state.get_data()
    title = data.get("target_chat_title") or t("entry.exit.default_group", locale)
    await state.clear()
    await safe_send_message(
        bot,
        message.chat.id,
        t("entry.exit.done", locale, title=title),
        reply_to_message_id=message.message_id,
        parse_mode=None,
    )
