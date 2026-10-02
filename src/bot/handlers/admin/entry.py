"""管理员控制台入口命令：/start、/chat、/exit、/cancel。

命令处理器统一注册在文本输入型 FSM 处理器之前，
避免输入过程中误发的命令被当成输入文本吞掉。
"""

from aiogram import F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminProxyChatState
from src.bot.utils.sender import safe_send_message
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo

from .keyboards import (
    _build_proxy_chat_keyboard,
    _build_root_keyboard,
    _render_root_text,
)


@admin_router.message(Command("start"), SuperAdminFilter())
async def cmd_admin_start(message: Message, state: FSMContext) -> None:
    # 打开控制台即视为离开其他流程，清理可能残留的文本输入/代理会话状态
    await state.clear()
    bot = message.bot
    await safe_send_message(bot, message.chat.id, _render_root_text())
    await bot.send_message(
        chat_id=message.chat.id,
        text="👇 请选择操作：",
        reply_markup=_build_root_keyboard(),
    )


@admin_router.message(Command("start"), F.chat.type == "private")
async def cmd_user_start(message: Message) -> None:
    bot = message.bot
    text = (
        "👋 您好！我是 **Memoflow**，Telegram 群聊专属时空记忆智能体。\n\n"
        "✨ **核心功能**：\n"
        "1. **精准时空感知**：支持相对时间推算、群聊记忆溯源；\n"
        "2. **分级长程记忆**：短期引用树溯源与长期会话分块检索；\n"
        "3. **全模态元数据记忆**：记录文本、图片、语音、文档与转发信息。\n\n"
        "💡 **使用方法**：\n"
        "请将我添加到您的 Telegram 群组中并在群内 `@机器人` 或回复我的消息进行对话。\n\n"
        "⚠️ 注：系统管理与配置功能仅限超级管理员在私聊中使用。"
    )
    await safe_send_message(bot, message.chat.id, text, reply_to_message_id=message.message_id)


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
        )
    else:
        await safe_send_message(
            bot,
            message.chat.id,
            "ℹ️ 当前没有进行中的操作。",
            reply_to_message_id=message.message_id,
        )


@admin_router.message(Command("chat"), SuperAdminFilter(), F.chat.type == "private")
async def cmd_proxy_chat(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    chat_repo: ChatRepository | None = None,
) -> None:
    """在私聊中发起指定群组的代理问答会话（基于 FSM 有限状态机）"""
    bot = message.bot
    repo = chat_repo or default_chat_repo

    # /chat 不再接受 chat_id 参数，统一走内联键盘选择
    chats = await repo.list_all_chats(session)
    if not chats:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 当前数据库中尚无任何群组记录。请先将 Bot 添加到目标群组中。",
            reply_to_message_id=message.message_id,
        )
        return

    await state.clear()
    kb = _build_proxy_chat_keyboard(chats)
    await bot.send_message(
        chat_id=message.chat.id,
        text="👑 **请选择您要进入对话上下文的目标群组：**",
        reply_markup=kb,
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
    )
