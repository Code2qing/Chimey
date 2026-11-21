"""超级管理员控制台：Telegram 机器人资产管理与群组归属切换模块。"""

import html
import logging

import redis.asyncio as aioredis
from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.manager import bot_manager
from src.bot.states import AdminBotInputState
from src.bot.utils.chat_status import set_chat_assigned_bot_id
from src.db.redis import get_redis_client
from src.db.repositories import (
    BotRepository,
    ChatRepository,
)
from src.db.repositories import (
    bot_repo as default_bot_repo,
)
from src.db.repositories import (
    chat_repo as default_chat_repo,
)
from src.db.session import SessionFactory

from .keyboards import (
    _build_assign_bot_keyboard,
    _build_bot_detail_keyboard,
    _build_bots_keyboard,
    _refresh_basic_settings,
)
from .utils import _edit_panel, _html_to_plain_fallback, _parse_cb_chat_id

logger = logging.getLogger("memoflow.admin.bots")


def _render_bots_overview_text(bots: list) -> str:
    """渲染机器人管理面板首页文本"""
    active_count = sum(1 for b in bots if b.is_active)
    return (
        "🤖 <b>Telegram 机器人管理</b>\n\n"
        f"- 已纳管 Bot 总数：<code>{len(bots)}</code> 个\n"
        f"- 在线运行中：<code>{active_count}</code> 个\n\n"
        "点击下方机器人查看详情、启停调度或设为主控默认。\n"
        "亦可点击「➕ 添加新机器人」热挂载上线新 Bot。"
    )


def _render_bot_detail_text(bot_acc, chat_count: int) -> str:
    """渲染单个 Bot 的详情面板文本。"""
    status_tag = "🟢 在线运行中" if bot_acc.is_active else "🔴 已停用"
    role_tag = "⭐ 主控默认机器人" if bot_acc.is_default else "普通成员机器人"
    return (
        f"🤖 <b>机器人详情：@{html.escape(bot_acc.username or '')}</b>\n\n"
        f"- ID：<code>{bot_acc.bot_id}</code>\n"
        f"- 昵称：{html.escape(bot_acc.display_name or '')}\n"
        f"- 调度状态：{status_tag}\n"
        f"- 角色地位：{role_tag}\n"
        f"- 管辖群组：<code>{chat_count}</code> 个群\n\n"
        "可在此停用/启用调度，或设为主控默认机器。"
    )


@admin_router.callback_query(F.data == "adm:bots", SuperAdminFilter())
async def cb_admin_bots_root(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    bot_repository: BotRepository = default_bot_repo,
) -> None:
    """机器人管理首页：列出系统内所有纳管的机器人"""
    await state.clear()
    async with session_factory() as session:
        bots = await bot_repository.list_all_bots(session)
    await _edit_panel(callback, _render_bots_overview_text(bots), _build_bots_keyboard(bots), is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:bot:view:"), SuperAdminFilter())
async def cb_admin_bot_view(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    bot_repository: BotRepository = default_bot_repo,
    chat_repository: ChatRepository = default_chat_repo,
) -> None:
    """查看指定 Bot 的详情、管辖群数与快捷操作"""
    await state.clear()
    bot_id_str = (callback.data or "").split(":")[-1]
    if not bot_id_str.isdigit():
        await callback.answer("参数非法", show_alert=True)
        return

    async with session_factory() as session:
        bot_acc = await bot_repository.get_bot(session, int(bot_id_str))
        chats = await chat_repository.list_chats_by_bot(session, bot_acc.bot_id) if bot_acc else []
    if not bot_acc:
        await callback.answer("机器人记录不存在", show_alert=True)
        return

    kb = _build_bot_detail_keyboard(bot_acc.bot_id, bot_acc.is_active, bot_acc.is_default)
    await _edit_panel(callback, _render_bot_detail_text(bot_acc, len(chats)), kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:bot:toggle:"), SuperAdminFilter())
async def cb_admin_bot_toggle(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    bot_repository: BotRepository = default_bot_repo,
) -> None:
    """切换指定机器人的激活调度状态"""
    bot_id_str = (callback.data or "").split(":")[-1]
    if not bot_id_str.isdigit():
        await callback.answer("参数非法", show_alert=True)
        return
    async with session_factory() as session:
        bot_acc = await bot_repository.get_bot(session, int(bot_id_str))
    if not bot_acc:
        await callback.answer("机器人记录不存在", show_alert=True)
        return
    if bot_acc.is_default and bot_acc.is_active:
        await callback.answer("⚠️ 默认主控机器人受保护，禁止停用！请先将其他机器人设为主控。", show_alert=True)
        return
    new_active = not bot_acc.is_active
    async with session_factory.begin() as session:
        await bot_repository.set_bot_active(session, bot_acc.bot_id, is_active=new_active)
    bot_manager.set_bot_active(bot_acc.bot_id, is_active=new_active)
    msg = "已启用该机器人" if new_active else "已在运行时停用该机器人（下次重启将彻底停止轮询）"
    await callback.answer(msg)
    async with session_factory() as session:
        bots = await bot_repository.list_all_bots(session)
    await _edit_panel(callback, _render_bots_overview_text(bots), _build_bots_keyboard(bots), is_html=True)


@admin_router.callback_query(F.data.startswith("adm:bot:setdefault:"), SuperAdminFilter())
async def cb_admin_bot_setdefault(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    bot_repository: BotRepository = default_bot_repo,
) -> None:
    """将指定机器人设为主控默认机器人"""
    bot_id_str = (callback.data or "").split(":")[-1]
    if not bot_id_str.isdigit():
        await callback.answer("参数非法", show_alert=True)
        return
    bot_id = int(bot_id_str)
    async with session_factory.begin() as session:
        await bot_repository.set_default_bot(session, bot_id)
    bot_manager.set_default_bot_id(bot_id)
    await callback.answer("已设为主控默认机器人")
    async with session_factory() as session:
        bots = await bot_repository.list_all_bots(session)
    await _edit_panel(callback, _render_bots_overview_text(bots), _build_bots_keyboard(bots), is_html=True)


@admin_router.callback_query(F.data == "adm:bot:add", SuperAdminFilter())
async def cb_admin_bot_add(callback: CallbackQuery, state: FSMContext) -> None:
    """引导管理员输入待添加的 Bot Token"""
    await state.set_state(AdminBotInputState.waiting_token)
    text = (
        "➕ <b>添加新 Telegram 机器人</b>\n\n"
        "请向本对话发送待纳管的机器人 <b>Bot Token</b>（格式如 <code>123456789:ABCdef...</code>）。\n\n"
        "系统将在线验证有效性、加密存储凭据并配置命令菜单（重启服务后正式上线接入）。\n"
        "如需取消，请发送 /cancel。"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 取消返回", callback_data="adm:bots")]]
    )
    await _edit_panel(callback, text, kb, is_html=True)
    await callback.answer()


@admin_router.message(AdminBotInputState.waiting_token, SuperAdminFilter())
async def msg_admin_bot_token_input(
    message: Message, state: FSMContext, session_factory: SessionFactory
) -> None:
    """接收并在线验活新 Bot Token，安全完成加密纳管"""
    token = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    if not token or ":" not in token:
        await message.answer("⚠️ Token 格式不正确，请重新输入或发送 /cancel 取消。", parse_mode=None)
        return
    try:
        acc = await bot_manager.register_new_bot(session_factory=session_factory, token=token)
        await state.clear()
        reply_text = (
            "✅ <b>新机器人添加成功！</b>\n\n"
            f"- 用户名：@{html.escape(acc.username or '')}\n"
            f"- 昵称：{html.escape(acc.display_name or '')}\n"
            f"- Bot ID：<code>{acc.bot_id}</code>\n\n"
            "凭证已加密存入数据库并完成命令菜单配置。\n"
            "⚠️ 提示：受 Telegram 长轮询机制限制，新机器人将在下一次服务重启时自动加载上线。"
        )
        try:
            await message.answer(reply_text, parse_mode="HTML")
        except TelegramBadRequest:
            await message.answer(_html_to_plain_fallback(reply_text), parse_mode=None)
    except Exception as e:
        logger.error("Failed to register new bot token: %s", e)
        await message.answer("❌ 机器人验证或入库失败，请检查 Token 是否有效或网络是否畅通。", parse_mode=None)


@admin_router.callback_query(F.data.startswith("adm:cbot_menu:"), SuperAdminFilter())
async def cb_admin_chat_bot_menu(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repository: ChatRepository = default_chat_repo,
    bot_repository: BotRepository = default_bot_repo,
) -> None:
    """打开群组负责机器人切换列表"""
    chat_id = _parse_cb_chat_id(callback.data)
    if not chat_id:
        await callback.answer("参数非法", show_alert=True)
        return
    async with session_factory() as session:
        chat = await chat_repository.get_chat(session, chat_id)
        bots = await bot_repository.list_active_bots(session) if chat else []
    if not chat:
        await callback.answer("群组不存在", show_alert=True)
        return
    cur_bot_disp = html.escape(str(chat.bot_id)) if chat.bot_id else "未绑定"
    text = (
        "🤖 <b>群组负责 Bot 切换</b>\n\n"
        f"目标群组：<b>{html.escape(chat.title or f'Chat {chat_id}')}</b> (<code>{chat.chat_id}</code>)\n"
        f"当前绑定：<code>{cur_bot_disp}</code>\n\n"
        "请选择由哪个机器人负责该群组的消息摄入与问答交互："
    )
    kb = _build_assign_bot_keyboard(chat_id, bots, chat.bot_id)
    await _edit_panel(callback, text, kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:cbot_set:"), SuperAdminFilter())
async def cb_admin_chat_bot_set(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repository: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
    bot_repository: BotRepository = default_bot_repo,
) -> None:
    """保存群组负责机器人的切换设置"""
    parts = (callback.data or "").split(":")
    if len(parts) < 4:
        await callback.answer("参数错误", show_alert=True)
        return
    if not parts[2].lstrip("-").isdigit() or not parts[3].isdigit():
        await callback.answer("参数错误", show_alert=True)
        return
    chat_id, bot_id = int(parts[2]), int(parts[3])
    r = redis_client or get_redis_client()
    await set_chat_assigned_bot_id(r, session_factory, chat_id, bot_id, chat_repo=chat_repository)
    await callback.answer("负责 Bot 切换成功")
    await _refresh_basic_settings(
        callback, session_factory, chat_id, chat_repository, bot_repository
    )
