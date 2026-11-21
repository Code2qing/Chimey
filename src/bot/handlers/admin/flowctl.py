"""Agent 问答流控配置：群级并发数、24h 问答上限。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPanelInputState
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory

from .consts import AGENT_FLOW_CONTROL_ITEMS
from .keyboards import _build_flowctl_keyboard, _render_flowctl_text
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id


@admin_router.callback_query(F.data.startswith("adm:flowmenu:"), SuperAdminFilter())
async def cb_flowctl_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """进入 Agent 问答流控配置菜单；顺带清理可能残留的文本输入状态"""
    await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return
    await _edit_panel(
        callback,
        _render_flowctl_text(chat),
        _build_flowctl_keyboard(chat, chat_id),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:flow:"), SuperAdminFilter())
async def cb_flowctl_input(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """进入某流控配置项的文本输入状态"""
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    key = parts[3] if len(parts) > 3 else None
    if chat_id is None or key not in AGENT_FLOW_CONTROL_ITEMS:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return

    db_field, label, hint = AGENT_FLOW_CONTROL_ITEMS[key]
    current = getattr(chat, db_field, None)
    cur_disp = html.escape(str(current)) if current is not None else "未设置"

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(panel_chat_id=chat_id, config_key=key, config_scope="agent_flow")
    await _edit_panel(
        callback,
        f"🚦 <b>{html.escape(label)}</b>\n\n当前值：<code>{cur_disp}</code>\n\n"
        f"{hint}\n发送 /cancel 可取消。",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:flowmenu:{chat_id}")]
            ]
        ),
        is_html=True,
    )
    await callback.answer()
