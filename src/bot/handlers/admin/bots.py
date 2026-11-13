"""超级管理员控制台：Telegram 机器人资产管理与群组归属切换模块。"""

import logging

import redis.asyncio as aioredis
from aiogram import F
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
    _refresh_chat_menu,
)
from .utils import _edit_panel, _parse_cb_chat_id

logger = logging.getLogger("memoflow.admin.bots")


def _render_bots_overview_text(bots: list) -> str:
    """渲染机器人管理面板首页文本"""
    active_count = sum(1 for b in bots if b.is_active)
    return (
        "🤖 **Telegram 机器人管理**\n\n"
        f"- 已纳管 Bot 总数：`{len(bots)}` 个\n"
        f"- 在线运行中：`{active_count}` 个\n\n"
        "点击下方机器人查看详情、启停调度或设为主控默认。\n"
        "亦可点击「➕ 添加新机器人」热挂载上线新 Bot。"
    )


def _render_bot_detail_text(bot_acc, chat_count: int) -> str:
    """渲染单个 Bot 的详情面板文本。"""
    status_tag = "🟢 在线运行中" if bot_acc.is_active else "🔴 已停用"
    role_tag = "⭐ 主控默认机器人" if bot_acc.is_default else "普通成员机器人"
    return (
        f"🤖 **机器人详情：@{bot_acc.username}**\n\n"
        f"- ID：`{bot_acc.bot_id}`\n"
        f"- 昵称：{bot_acc.display_name}\n"
        f"- 调度状态：{status_tag}\n"
        f"- 角色地位：{role_tag}\n"
        f"- 管辖群组：`{chat_count}` 个群\n\n"
        "可在此停用/启用调度，或设为主控默认机器。"
    )


@admin_router.callback_query(F.data == "adm:bots", SuperAdminFilter())
async def cb_admin_bots_root(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    bot_repository: BotRepository | None = None,
) -> None:
    """机器人管理首页：列出系统内所有纳管的机器人"""
    await state.clear()
    repo = bot_repository or default_bot_repo
    async with session_factory() as session:
        bots = await repo.list_all_bots(session)
    await _edit_panel(callback, _render_bots_overview_text(bots), _build_bots_keyboard(bots))
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:bot:view:"), SuperAdminFilter())
async def cb_admin_bot_view(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    bot_repository: BotRepository | None = None,
    chat_repository: ChatRepository | None = None,
) -> None:
    """查看指定 Bot 的详情、管辖群数与快捷操作"""
    await state.clear()
    bot_id_str = (callback.data or "").split(":")[-1]
    if not bot_id_str.isdigit():
        await callback.answer("参数非法", show_alert=True)
        return

    b_repo = bot_repository or default_bot_repo
    c_repo = chat_repository or default_chat_repo
    async with session_factory() as session:
        bot_acc = await b_repo.get_bot(session, int(bot_id_str))
        chats = await c_repo.list_chats_by_bot(session, bot_acc.bot_id) if bot_acc else []
    if not bot_acc:
        await callback.answer("机器人记录不存在", show_alert=True)
        return

    kb = _build_bot_detail_keyboard(bot_acc.bot_id, bot_acc.is_active, bot_acc.is_default)
    await _edit_panel(callback, _render_bot_detail_text(bot_acc, len(chats)), kb)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:bot:toggle:"), SuperAdminFilter())
async def cb_admin_bot_toggle(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    bot_repository: BotRepository | None = None,
) -> None:
    """切换指定机器人的激活调度状态"""
    bot_id_str = (callback.data or "").split(":")[-1]
    if not bot_id_str.isdigit():
        return
    b_repo = bot_repository or default_bot_repo
    async with session_factory() as session:
        bot_acc = await b_repo.get_bot(session, int(bot_id_str))
    if not bot_acc:
        return
    if bot_acc.is_default and bot_acc.is_active:
        await callback.answer("⚠️ 默认主控机器人受保护，禁止停用！请先将其他机器人设为主控。", show_alert=True)
        return
    new_active = not bot_acc.is_active
    async with session_factory.begin() as session:
        await b_repo.set_bot_active(session, bot_acc.bot_id, is_active=new_active)
    bot_manager.set_bot_active(bot_acc.bot_id, is_active=new_active)
    msg = "已启用该机器人" if new_active else "已在运行时停用该机器人（下次重启将彻底停止轮询）"
    await callback.answer(msg)
    async with session_factory() as session:
        bots = await b_repo.list_all_bots(session)
    await _edit_panel(callback, _render_bots_overview_text(bots), _build_bots_keyboard(bots))


@admin_router.callback_query(F.data.startswith("adm:bot:setdefault:"), SuperAdminFilter())
async def cb_admin_bot_setdefault(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    bot_repository: BotRepository | None = None,
) -> None:
    """将指定机器人设为主控默认机器人"""
    bot_id_str = (callback.data or "").split(":")[-1]
    if not bot_id_str.isdigit():
        return
    b_repo = bot_repository or default_bot_repo
    bot_id = int(bot_id_str)
    async with session_factory.begin() as session:
        await b_repo.set_default_bot(session, bot_id)
    bot_manager.set_default_bot_id(bot_id)
    await callback.answer("已设为主控默认机器人")
    async with session_factory() as session:
        bots = await b_repo.list_all_bots(session)
    await _edit_panel(callback, _render_bots_overview_text(bots), _build_bots_keyboard(bots))


@admin_router.callback_query(F.data == "adm:bot:add", SuperAdminFilter())
async def cb_admin_bot_add(callback: CallbackQuery, state: FSMContext) -> None:
    """引导管理员输入待添加的 Bot Token"""
    await state.set_state(AdminBotInputState.waiting_token)
    text = (
        "➕ **添加新 Telegram 机器人**\n\n"
        "请向本对话发送待纳管的机器人 **Bot Token**（格式如 `123456789:ABCdef...`）。\n\n"
        "系统将在线验证有效性、加密存储凭据并配置命令菜单（重启服务后正式上线接入）。\n"
        "如需取消，请发送 /cancel。"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 取消返回", callback_data="adm:bots")]]
    )
    await _edit_panel(callback, text, kb)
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
        await message.answer("⚠️ Token 格式不正确，请重新输入或发送 /cancel 取消。")
        return
    try:
        acc = await bot_manager.register_new_bot(session_factory=session_factory, token=token)
        await state.clear()
        reply_text = (
            f"✅ **新机器人添加成功！**\n\n"
            f"- 用户名：@{acc.username}\n"
            f"- 昵称：{acc.display_name}\n"
            f"- Bot ID：`{acc.bot_id}`\n\n"
            "凭证已加密存入数据库并完成命令菜单配置。\n"
            "⚠️ 提示：受 Telegram 长轮询机制限制，新机器人将在下一次服务重启时自动加载上线。"
        )
        await message.answer(reply_text)
    except Exception as e:
        logger.error("Failed to register new bot token: %s", e)
        await message.answer("❌ 机器人验证或入库失败，请检查 Token 是否有效或网络是否畅通。")


@admin_router.callback_query(F.data.startswith("adm:cbot_menu:"), SuperAdminFilter())
async def cb_admin_chat_bot_menu(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repository: ChatRepository | None = None,
    bot_repository: BotRepository | None = None,
) -> None:
    """打开群组负责机器人切换列表"""
    chat_id = _parse_cb_chat_id(callback.data)
    if not chat_id:
        await callback.answer("参数非法", show_alert=True)
        return
    c_repo = chat_repository or default_chat_repo
    b_repo = bot_repository or default_bot_repo
    async with session_factory() as session:
        chat = await c_repo.get_chat(session, chat_id)
        bots = await b_repo.list_active_bots(session) if chat else []
    if not chat:
        await callback.answer("群组不存在", show_alert=True)
        return
    text = (
        f"🤖 **群组负责 Bot 切换**\n\n"
        f"目标群组：**{chat.title}** (`{chat.chat_id}`)\n"
        f"当前绑定：`{chat.bot_id or '未绑定'}`\n\n"
        "请选择由哪个机器人负责该群组的消息摄入与问答交互："
    )
    kb = _build_assign_bot_keyboard(chat_id, bots, chat.bot_id)
    await _edit_panel(callback, text, kb)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:cbot_set:"), SuperAdminFilter())
async def cb_admin_chat_bot_set(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repository: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """保存群组负责机器人的切换设置"""
    parts = (callback.data or "").split(":")
    if len(parts) < 4:
        return
    if not parts[2].lstrip("-").isdigit() or not parts[3].isdigit():
        await callback.answer("参数错误", show_alert=True)
        return
    chat_id, bot_id = int(parts[2]), int(parts[3])
    c_repo = chat_repository or default_chat_repo
    r = redis_client or get_redis_client()
    await set_chat_assigned_bot_id(r, session_factory, chat_id, bot_id, chat_repo=c_repo)
    await callback.answer("负责 Bot 切换成功")
    await _refresh_chat_menu(callback, session_factory, chat_id, c_repo, r)
