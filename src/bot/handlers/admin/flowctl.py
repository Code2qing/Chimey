"""Agent 问答流控配置：并发数、每日 Credits/次数限额、个人滑动窗口与按群最大迭代轮数。"""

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
from src.i18n import resolve_admin_locale, t
from src.services.global_config import get_global_config
from src.services.global_config_schema import normalize_chat_max_iterations

from .consts import AGENT_FLOW_CONTROL_ITEMS, get_flow_control_item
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
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return
    await _edit_panel(
        callback,
        _render_flowctl_text(chat, locale=locale),
        _build_flowctl_keyboard(chat, chat_id, locale=locale),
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
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    key = parts[3] if len(parts) > 3 else None
    if chat_id is None or key not in AGENT_FLOW_CONTROL_ITEMS:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return

    db_field, label, hint = get_flow_control_item(key, locale)
    current = getattr(chat, db_field, None)
    rows: list[list[InlineKeyboardButton]] = []
    if key == "max_iterations":
        global_iter = get_global_config().llm_max_iterations
        normalized_iter = normalize_chat_max_iterations(current)
        cur_disp = (
            t("adm.flow.iter_disp_override", locale, val=normalized_iter)
            if normalized_iter is not None
            else t("adm.flow.iter_disp_global", locale, val=global_iter)
        )
        if normalized_iter is not None:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=t("adm.flow.btn_reset_iter", locale, val=global_iter),
                        callback_data=f"adm:flowreset:{chat_id}:max_iterations",
                    )
                ]
            )
    else:
        cur_disp = str(current) if current is not None else t("common.status.unset", locale)
    rows.append(
        [InlineKeyboardButton(text=t("common.btn.back", locale), callback_data=f"adm:flowmenu:{chat_id}")]
    )

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(panel_chat_id=chat_id, config_key=key, config_scope="agent_flow")
    await _edit_panel(
        callback,
        t(
            "adm.flow.input_prompt",
            locale,
            label=html.escape(label),
            current=html.escape(cur_disp),
            hint=hint,
        ),
        InlineKeyboardMarkup(inline_keyboard=rows),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:flowreset:"), SuperAdminFilter())
async def cb_flowctl_reset(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """将可继承的群流控配置项（如最大迭代轮数）恢复为跟随全局默认。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    key = parts[3] if len(parts) > 3 else None
    if chat_id is None or key != "max_iterations":
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return
    async with session_factory.begin() as session:
        await chat_repo.update_agent_flow_control(
            session, chat_id=chat_id, agent_max_iterations=None
        )
    refreshed = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not refreshed:
        return
    await _edit_panel(
        callback,
        _render_flowctl_text(refreshed, locale=locale),
        _build_flowctl_keyboard(refreshed, chat_id, locale=locale),
        is_html=True,
    )
    await callback.answer(t("adm.flow.toast.iter_reset", locale))
