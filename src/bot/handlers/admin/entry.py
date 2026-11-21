"""管理员控制台入口命令：/start、/chat、/exit、/cancel。

命令处理器统一注册在文本输入型 FSM 处理器之前，
避免输入过程中误发的命令被当成输入文本吞掉。
"""

import redis.asyncio as aioredis
from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminProxyChatState
from src.bot.utils.chat_status import set_chat_active
from src.bot.utils.sender import safe_send_message
from src.db.redis import get_redis_client
from src.db.repositories import BotRepository, ChatRepository
from src.db.repositories import bot_repo as default_bot_repo
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory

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
    session_factory: SessionFactory | None = None,
    chat_repo: ChatRepository = default_chat_repo,
    bot_repo: BotRepository = default_bot_repo,
) -> None:
    # 打开控制台即视为离开其他流程，清理可能残留的文本输入/代理会话状态
    await state.clear()
    total_chats, active_chats, active_bots = await _load_root_overview(
        session_factory, chat_repo=chat_repo, bot_repo=bot_repo
    )
    text = _render_root_text(total_chats, active_chats, active_bots)
    await _send_panel_message(
        message.bot,
        message.chat.id,
        text,
        reply_markup=_build_root_keyboard(),
        is_html=True,
    )


@admin_router.message(Command("start"), F.chat.type == "private")
async def cmd_user_start(message: Message) -> None:
    bot = message.bot
    text = (
        "👋 您好！我是 <b>Memoflow</b>，Telegram 群聊专属时空记忆智能体。\n\n"
        "✨ <b>核心功能</b>：\n"
        "1. <b>精准时空感知</b>：支持相对时间推算、群聊记忆溯源；\n"
        "2. <b>分级长程记忆</b>：短期引用树溯源与长期会话分块检索；\n"
        "3. <b>全模态元数据记忆</b>：记录文本、图片、语音、文档与转发信息。\n\n"
        "💡 <b>使用方法</b>：\n"
        "请将我添加到您的 Telegram 群组中并在群内 <code>@机器人</code> 或回复我的消息进行对话。\n\n"
        "⚠️ 注：系统管理与配置功能仅限超级管理员在私聊中使用。"
    )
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
    current = await state.get_state()
    await state.clear()
    if current:
        await safe_send_message(
            bot,
            message.chat.id,
            "✅ 已取消当前操作，状态已重置。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
    else:
        await safe_send_message(
            bot,
            message.chat.id,
            "ℹ️ 当前没有进行中的操作。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )


async def _resolve_activate_target(
    message: Message, command: CommandObject
) -> tuple[int, str] | None:
    """解析 /activate 参数并向 Telegram 拉取群信息；失败时直接回复并返回 None。"""
    bot = message.bot
    raw = (command.args or "").strip().split()
    if not raw:
        await safe_send_message(
            bot, message.chat.id,
            "用法：/activate <群组ID>\n例如：/activate -100123456789\n\n群组 ID 可在未激活群的提示消息里复制。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return None
    try:
        chat_id = int(raw[0])
    except ValueError:
        await safe_send_message(
            bot, message.chat.id, "❌ 群组 ID 格式不正确，应为数字（例如 -100123456789）。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return None
    try:
        chat = await bot.get_chat(chat_id)
    except TelegramBadRequest:
        await safe_send_message(
            bot, message.chat.id, "❌ 无法获取该群组信息，请确认 ID 正确且 Bot 已在群内。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return None
    return chat_id, getattr(chat, "title", None) or "Telegram Group"


@admin_router.message(Command("activate"), SuperAdminFilter(), F.chat.type == "private")
async def cmd_activate_group(
    message: Message,
    command: CommandObject,
    session_factory: SessionFactory,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """私聊激活指定群组：/activate <chat_id>。"""
    resolved = await _resolve_activate_target(message, command)
    if resolved is None:
        return
    chat_id, title = resolved
    r = redis_client or get_redis_client()
    await set_chat_active(r, session_factory, chat_id, True, title=title)
    await safe_send_message(
        message.bot,
        message.chat.id,
        f"✅ 群组「{title}」({chat_id}) 已激活，消息开始入库。",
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
    async with session_factory() as session:
        chats = await chat_repo.list_all_chats(session)
        kb = _build_proxy_chat_keyboard(chats) if chats else None
    if not kb:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 当前数据库中尚无任何群组记录。请先将 Bot 添加到目标群组中。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    await state.clear()
    await _send_panel_message(
        bot,
        message.chat.id,
        "👑 <b>请选择您要进入对话上下文的目标群组：</b>",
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
    current_state = await state.get_state()
    if current_state != AdminProxyChatState.chatting:
        await safe_send_message(
            bot,
            message.chat.id,
            "ℹ️ 您当前未处于任何群组的代理会话模式中。\n发送 /chat 可选择目标群组进入会话。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return

    data = await state.get_data()
    title = data.get("target_chat_title", "群组")
    await state.clear()
    await safe_send_message(
        bot,
        message.chat.id,
        f"🔴 已退出【{title}】的代理会话模式，恢复超级管理员控制台。",
        reply_to_message_id=message.message_id,
        parse_mode=None,
    )
