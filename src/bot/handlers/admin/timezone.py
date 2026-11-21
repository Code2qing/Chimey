"""群组时区设置：预设选择与自定义文本输入。"""

import html
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import redis.asyncio as aioredis
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPanelInputState
from src.bot.utils.chat_status import invalidate_chat_proactive_config
from src.bot.utils.sender import safe_send_message
from src.db.redis import get_redis_client
from src.db.repositories import BotRepository, ChatRepository
from src.db.repositories import bot_repo as default_bot_repo
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory

from .keyboards import (
    _build_tzmenu_keyboard,
    _load_basic_settings_parts,
    _refresh_basic_settings,
)
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id, _send_panel_message


@admin_router.callback_query(F.data.startswith("adm:tzmenu:"), SuperAdminFilter())
async def cb_timezone_menu(
    callback: CallbackQuery, state: FSMContext | None = None
) -> None:
    if state is not None:
        await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    await _edit_panel(
        callback,
        "🌍 <b>请选择群组时区：</b>",
        _build_tzmenu_keyboard(chat_id),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:settz:"), SuperAdminFilter())
async def cb_set_timezone(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
    bot_repo: BotRepository = default_bot_repo,
) -> None:
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    tz_str = parts[3] if len(parts) > 3 else None
    if chat_id is None or not tz_str:
        await callback.answer("参数解析失败", show_alert=True)
        return
    try:
        ZoneInfo(tz_str)
    except ZoneInfoNotFoundError:
        await callback.answer(f"无效的时区名称: {tz_str}", show_alert=True)
        return

    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return
    async with session_factory.begin() as session:
        await chat_repo.update_timezone(session, chat_id=chat_id, timezone=tz_str)
    await invalidate_chat_proactive_config(redis_client or get_redis_client(), chat_id)
    await callback.answer(f"时区已更新为 {tz_str}")
    await _refresh_basic_settings(callback, session_factory, chat_id, chat_repo, bot_repo)


@admin_router.callback_query(F.data.startswith("adm:tzcustom:"), SuperAdminFilter())
async def cb_timezone_custom(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """进入自定义时区文本输入状态"""
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_tz_custom)
    await state.update_data(panel_chat_id=chat_id)
    await _edit_panel(
        callback,
        f"🌍 <b>自定义时区</b>\n\n当前时区：<code>{html.escape(str(chat.timezone))}</code>\n\n"
        "请直接发送时区名称（如 <code>Asia/Shanghai</code>、<code>UTC</code>、<code>America/New_York</code>）。\n"
        "发送 /cancel 可取消。",
        InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:tzmenu:{chat_id}")]]
        ),
        is_html=True,
    )
    await callback.answer()


async def _reply_tz_updated(
    bot,
    reply_chat_id: int,
    session_factory: SessionFactory,
    chat_id: int,
    tz_str: str,
    repo: ChatRepository,
    _redis_client: aioredis.Redis | None,
    bot_repo: BotRepository = default_bot_repo,
) -> None:
    chat, menu_text, kb = await _load_basic_settings_parts(
        session_factory, chat_id, repo, bot_repo
    )
    await _send_panel_message(
        bot,
        reply_chat_id,
        f"✅ 群组 <code>{chat_id}</code> 的时区已更新为 <code>{html.escape(tz_str)}</code>。",
        is_html=True,
    )
    if chat:
        await _send_panel_message(
            bot,
            reply_chat_id,
            menu_text,
            reply_markup=kb,
            is_html=True,
        )


@admin_router.message(
    AdminPanelInputState.waiting_tz_custom,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_custom_timezone_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
    bot_repo: BotRepository = default_bot_repo,
) -> None:
    bot = message.bot
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    tz_str = (message.text or "").strip()
    if not chat_id:
        await state.clear()
        await safe_send_message(bot, message.chat.id, "⚠️ 输入状态已失效，请重新操作。", parse_mode=None)
        return
    try:
        ZoneInfo(tz_str)
    except ZoneInfoNotFoundError:
        await safe_send_message(
            bot, message.chat.id,
            f"❌ 无效的时区名称：「{tz_str}」。\n请重新发送有效时区，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    async with session_factory.begin() as session:
        await chat_repo.update_timezone(session, chat_id=chat_id, timezone=tz_str)
    await invalidate_chat_proactive_config(redis_client or get_redis_client(), chat_id)
    await state.clear()
    await _reply_tz_updated(
        bot, message.chat.id, session_factory, chat_id, tz_str, chat_repo, redis_client, bot_repo
    )
