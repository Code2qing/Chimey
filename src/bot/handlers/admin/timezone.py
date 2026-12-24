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
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t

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
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    await _edit_panel(
        callback,
        t("adm.tz.select_title", locale),
        _build_tzmenu_keyboard(chat_id, locale=locale),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:settz:"), SuperAdminFilter())
async def cb_set_timezone(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    locale = resolve_admin_locale(callback)
    parts = callback.data.split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    tz_str = parts[3] if len(parts) > 3 else None
    if chat_id is None or not tz_str:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    try:
        ZoneInfo(tz_str)
    except ZoneInfoNotFoundError:
        await callback.answer(t("adm.tz.invalid", locale, tz=tz_str), show_alert=True)
        return

    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return
    async with session_factory.begin() as session:
        await chat_repo.update_timezone(session, chat_id=chat_id, timezone=tz_str)
    await invalidate_chat_proactive_config(redis_client or get_redis_client(), chat_id)
    await callback.answer(t("adm.tz.updated_toast", locale, tz=tz_str))
    await _refresh_basic_settings(callback, session_factory, chat_id, chat_repo, locale=locale)


@admin_router.callback_query(F.data.startswith("adm:tzcustom:"), SuperAdminFilter())
async def cb_timezone_custom(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """进入自定义时区文本输入状态"""
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_tz_custom)
    await state.update_data(panel_chat_id=chat_id)
    await _edit_panel(
        callback,
        t("adm.tz.custom_prompt", locale, tz=html.escape(str(chat.timezone))),
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=t("common.btn.back", locale), callback_data=f"adm:tzmenu:{chat_id}")]
            ]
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
    *,
    locale: str | None = None,
) -> None:
    chat, menu_text, kb = await _load_basic_settings_parts(
        session_factory, chat_id, repo, locale=locale
    )
    await _send_panel_message(
        bot,
        reply_chat_id,
        t("adm.tz.updated_msg", locale, chat_id=chat_id, tz=html.escape(tz_str)),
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
) -> None:
    bot = message.bot
    locale = resolve_admin_locale(message)
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    tz_str = (message.text or "").strip()
    if not chat_id:
        await state.clear()
        await safe_send_message(bot, message.chat.id, t("adm.err.state_expired", locale), parse_mode=None)
        return
    try:
        ZoneInfo(tz_str)
    except ZoneInfoNotFoundError:
        await safe_send_message(
            bot,
            message.chat.id,
            t("adm.tz.invalid_input", locale, tz=tz_str),
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return
    async with session_factory.begin() as session:
        await chat_repo.update_timezone(session, chat_id=chat_id, timezone=tz_str)
    await invalidate_chat_proactive_config(redis_client or get_redis_client(), chat_id)
    await state.clear()
    await _reply_tz_updated(
        bot, message.chat.id, session_factory, chat_id, tz_str, chat_repo, locale=locale
    )
