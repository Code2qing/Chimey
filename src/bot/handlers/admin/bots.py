"""超级管理员控制台：已加载 Telegram 机器人只读总览与群组归属切换。"""

import html
import logging
from collections.abc import Sequence

import redis.asyncio as aioredis
from aiogram import F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.manager import BotInfo, bot_manager
from src.bot.utils.chat_status import set_chat_assigned_bot_id
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory

from .keyboards import (
    _build_assign_bot_keyboard,
    _build_bot_detail_keyboard,
    _build_bots_keyboard,
    _refresh_basic_settings,
)
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id, _parse_cb_int

logger = logging.getLogger("memoflow.admin.bots")

_LEGACY_BOT_TOKEN_STATE = "AdminBotInputState:waiting_token"
_LEGACY_MIGRATION_NOTICE = (
    "ℹ️ 在线增删/启停 Bot 功能已移除，请直接编辑 .env 中的 "
    "TELEGRAM_BOT_TOKEN / TELEGRAM_BOT_TOKENS 并重启服务。"
)


def _render_bots_overview_text(bots: Sequence[BotInfo]) -> str:
    """渲染在线机器人只读总览面板文本。"""
    return (
        "🤖 <b>Telegram 机器人状态</b>\n\n"
        f"- 当前在线 Bot：<code>{len(bots)}</code> 个\n\n"
        "点击下方机器人查看 ID 与管辖群组。\n"
        "💡 增删机器人或修改 Token 请直接编辑 <code>.env</code> 中的 "
        "<code>TELEGRAM_BOT_TOKEN</code> / <code>TELEGRAM_BOT_TOKENS</code> 后重启服务。"
    )


def _render_bot_detail_text(bot_info: BotInfo, chat_count: int) -> str:
    """渲染单个在线 Bot 的详情面板文本。"""
    uname_disp = f"@{html.escape(bot_info.username)}" if bot_info.username else "（未设置用户名）"
    more_hint = "\n（下方仅展示前 10 个管辖群组快捷入口）" if chat_count > 10 else ""
    return (
        f"🤖 <b>机器人详情：{uname_disp}</b>\n\n"
        f"- ID：<code>{bot_info.bot_id}</code>\n"
        f"- 昵称：{html.escape(bot_info.display_name)}\n"
        f"- 运行状态：🟢 在线运行中\n"
        f"- 管辖群组：<code>{chat_count}</code> 个群{more_hint}\n\n"
        "如需在群组间调整负责 Bot，请进入对应群组的「⚙️ 基础设置 → 🤖 负责 Bot」。"
    )


async def _verify_bot_in_chat(bot_id: int, chat_id: int) -> str | None:
    """确认目标在线 Bot 确实在目标群组内；通过返回 None，否则返回弹窗错误提示。"""
    target_bot = bot_manager.get_bot(bot_id)
    if target_bot is None:
        return None
    try:
        member = await target_bot.get_chat_member(chat_id, bot_id)
    except (TelegramBadRequest, TelegramForbiddenError):
        return "目标机器人当前不在该群组中，请先将其拉入群内"
    except Exception as exc:
        logger.warning("校验目标 Bot (%s) 是否在群 (%s) 失败: %s", bot_id, chat_id, exc)
        return "无法验证目标机器人是否在群内，请稍后重试"
    if getattr(member, "status", None) in ("left", "kicked"):
        return "目标机器人当前不在该群组中，请先将其拉入群内"
    return None


@admin_router.callback_query(F.data == "adm:bots", SuperAdminFilter())
async def cb_admin_bots_root(callback: CallbackQuery, state: FSMContext) -> None:
    """机器人状态首页：展示当前由 .env 加载的所有在线机器人。"""
    await state.clear()
    bots = bot_manager.list_bot_infos()
    await _edit_panel(
        callback, _render_bots_overview_text(bots), _build_bots_keyboard(bots), is_html=True
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:bot:view:"), SuperAdminFilter())
async def cb_admin_bot_view(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repository: ChatRepository = default_chat_repo,
) -> None:
    """查看指定在线 Bot 的详情与管辖群组列表。"""
    await state.clear()
    bot_id = _parse_cb_int(callback.data, 3)
    if bot_id is None or bot_id <= 0:
        await callback.answer("参数非法", show_alert=True)
        return

    bot_info = bot_manager.get_bot_info(bot_id)
    if bot_info is None:
        await callback.answer("该机器人当前未加载或已下线", show_alert=True)
        return

    async with session_factory() as session:
        chats = await chat_repository.list_chats_by_bot(session, bot_info.bot_id)
    kb = _build_bot_detail_keyboard(chats)
    await _edit_panel(callback, _render_bot_detail_text(bot_info, len(chats)), kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(
    (F.data == "adm:bot:add")
    | F.data.startswith("adm:bot:toggle:")
    | F.data.startswith("adm:bot:setdefault:"),
    SuperAdminFilter(),
)
async def cb_admin_bot_legacy_removed(callback: CallbackQuery, state: FSMContext) -> None:
    """兼容升级后历史卡片里残留的旧版 Bot 管理按钮，避免客户端无限转圈并刷新为新版总览。"""
    await state.clear()
    bots = bot_manager.list_bot_infos()
    await _edit_panel(
        callback, _render_bots_overview_text(bots), _build_bots_keyboard(bots), is_html=True
    )
    await callback.answer("该操作已移除，请直接编辑 .env 管理 Bot 并重启服务", show_alert=True)


@admin_router.message(
    StateFilter(_LEGACY_BOT_TOKEN_STATE),
    SuperAdminFilter(),
    F.chat.type == "private",
)
async def msg_admin_bot_legacy_token_input(message: Message, state: FSMContext) -> None:
    """兜底升级瞬间 Redis 残留的旧版 Token 录入 FSM：立即焚毁敏感消息、清理状态并提示改用 .env。"""
    try:
        await message.delete()
    except Exception:
        pass
    await state.clear()
    await message.answer(_LEGACY_MIGRATION_NOTICE, parse_mode=None)


@admin_router.callback_query(F.data.startswith("adm:cbot_menu:"), SuperAdminFilter())
async def cb_admin_chat_bot_menu(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repository: ChatRepository = default_chat_repo,
) -> None:
    """打开群组负责机器人切换列表（支持手动指定在线 Bot 或恢复自动分配）。"""
    chat_id = _parse_cb_chat_id(callback.data)
    if not chat_id:
        await callback.answer("参数非法", show_alert=True)
        return
    async with session_factory() as session:
        chat = await chat_repository.get_chat(session, chat_id)
    if not chat:
        await callback.answer("群组不存在", show_alert=True)
        return
    bots = bot_manager.list_bot_infos()
    cur_bot_disp = html.escape(bot_manager.format_bot_label(chat.bot_id))
    text = (
        "🤖 <b>群组负责 Bot 切换</b>\n\n"
        f"目标群组：<b>{html.escape(chat.title or f'Chat {chat_id}')}</b> (<code>{chat.chat_id}</code>)\n"
        f"当前绑定：<code>{cur_bot_disp}</code>\n\n"
        "请选择由哪个在线机器人负责该群组的消息摄入与问答交互，或恢复自动分配："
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
) -> None:
    """保存群组负责机器人的手动指定设置（校验群存在、Bot 在线且位于群内）。"""
    chat_id = _parse_cb_int(callback.data, 2)
    bot_id = _parse_cb_int(callback.data, 3)
    if chat_id is None or bot_id is None or bot_id <= 0:
        await callback.answer("参数错误", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repository)
    if not chat:
        return
    if not bot_manager.is_bot_active(bot_id):
        await callback.answer("目标机器人当前不在线，请检查 .env 配置", show_alert=True)
        return
    membership_err = await _verify_bot_in_chat(bot_id, chat_id)
    if membership_err:
        await callback.answer(membership_err, show_alert=True)
        return
    r = redis_client or get_redis_client()
    await set_chat_assigned_bot_id(r, session_factory, chat_id, bot_id, chat_repo=chat_repository)
    await callback.answer("负责 Bot 切换成功")
    await _refresh_basic_settings(callback, session_factory, chat_id, chat_repository)


@admin_router.callback_query(F.data.startswith("adm:cbot_clear:"), SuperAdminFilter())
async def cb_admin_chat_bot_clear(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repository: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """清空群组手动绑定，恢复由首个到达的在线 Bot 自动分配。"""
    chat_id = _parse_cb_chat_id(callback.data)
    if not chat_id:
        await callback.answer("参数非法", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repository)
    if not chat:
        return
    r = redis_client or get_redis_client()
    await set_chat_assigned_bot_id(r, session_factory, chat_id, None, chat_repo=chat_repository)
    await callback.answer("已恢复自动分配")
    await _refresh_basic_settings(callback, session_factory, chat_id, chat_repository)
