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
from src.i18n import resolve_admin_locale, t

from .keyboards import (
    _build_assign_bot_keyboard,
    _build_bot_detail_keyboard,
    _build_bots_keyboard,
    _refresh_basic_settings,
)
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id, _parse_cb_int

logger = logging.getLogger("chimey.admin.bots")

_LEGACY_BOT_TOKEN_STATE = "AdminBotInputState:waiting_token"


def _render_bots_overview_text(bots: Sequence[BotInfo], *, locale: str | None = None) -> str:
    """渲染在线机器人只读总览面板文本。"""
    return t("adm.bots.overview", locale, count=len(bots))


def _render_bot_detail_text(
    bot_info: BotInfo, chat_count: int, *, locale: str | None = None
) -> str:
    """渲染单个在线 Bot 的详情面板文本。"""
    uname_disp = (
        f"@{html.escape(bot_info.username)}"
        if bot_info.username
        else t("adm.bots.no_username", locale)
    )
    more_hint = t("adm.bots.more_hint", locale) if chat_count > 10 else ""
    return t(
        "adm.bots.detail",
        locale,
        uname=uname_disp,
        bot_id=bot_info.bot_id,
        display_name=html.escape(bot_info.display_name),
        count=chat_count,
        more_hint=more_hint,
    )


async def _verify_bot_in_chat(
    bot_id: int, chat_id: int, *, locale: str | None = None
) -> str | None:
    """确认目标在线 Bot 确实在目标群组内；通过返回 None，否则返回弹窗错误提示。"""
    target_bot = bot_manager.get_bot(bot_id)
    if target_bot is None:
        return None
    try:
        member = await target_bot.get_chat_member(chat_id, bot_id)
    except (TelegramBadRequest, TelegramForbiddenError):
        return t("adm.bots.err.not_in_chat", locale)
    except Exception as exc:
        logger.warning("校验目标 Bot (%s) 是否在群 (%s) 失败: %s", bot_id, chat_id, exc)
        return t("adm.bots.err.verify_fail", locale)
    if getattr(member, "status", None) in ("left", "kicked"):
        return t("adm.bots.err.not_in_chat", locale)
    return None


@admin_router.callback_query(F.data == "adm:bots", SuperAdminFilter())
async def cb_admin_bots_root(callback: CallbackQuery, state: FSMContext) -> None:
    """机器人状态首页：展示当前由 .env 加载的所有在线机器人。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    bots = bot_manager.list_bot_infos()
    await _edit_panel(
        callback,
        _render_bots_overview_text(bots, locale=locale),
        _build_bots_keyboard(bots, locale=locale),
        is_html=True,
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
    locale = resolve_admin_locale(callback)
    bot_id = _parse_cb_int(callback.data, 3)
    if bot_id is None or bot_id <= 0:
        await callback.answer(t("adm.bots.err.invalid_param", locale), show_alert=True)
        return

    bot_info = bot_manager.get_bot_info(bot_id)
    if bot_info is None:
        await callback.answer(t("adm.bots.err.offline", locale), show_alert=True)
        return

    async with session_factory() as session:
        chats = await chat_repository.list_chats_by_bot(session, bot_info.bot_id)
    kb = _build_bot_detail_keyboard(chats, locale=locale)
    await _edit_panel(
        callback,
        _render_bot_detail_text(bot_info, len(chats), locale=locale),
        kb,
        is_html=True,
    )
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
    locale = resolve_admin_locale(callback)
    bots = bot_manager.list_bot_infos()
    await _edit_panel(
        callback,
        _render_bots_overview_text(bots, locale=locale),
        _build_bots_keyboard(bots, locale=locale),
        is_html=True,
    )
    await callback.answer(t("adm.bots.err.legacy_removed", locale), show_alert=True)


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
    locale = resolve_admin_locale(message)
    await message.answer(t("adm.bots.legacy_notice", locale), parse_mode=None)


@admin_router.callback_query(F.data.startswith("adm:cbot_menu:"), SuperAdminFilter())
async def cb_admin_chat_bot_menu(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repository: ChatRepository = default_chat_repo,
) -> None:
    """打开群组负责机器人切换列表（支持手动指定在线 Bot 或恢复自动分配）。"""
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if not chat_id:
        await callback.answer(t("adm.bots.err.invalid_param", locale), show_alert=True)
        return
    async with session_factory() as session:
        chat = await chat_repository.get_chat(session, chat_id)
    if not chat:
        await callback.answer(t("adm.bots.err.chat_missing", locale), show_alert=True)
        return
    bots = bot_manager.list_bot_infos()
    cur_bot_disp = html.escape(bot_manager.format_bot_label(chat.bot_id, locale=locale))
    text = t(
        "adm.bots.assign_body",
        locale,
        title=html.escape(chat.title or f"Chat {chat_id}"),
        chat_id=chat.chat_id,
        cur_bot=cur_bot_disp,
    )
    kb = _build_assign_bot_keyboard(chat_id, bots, chat.bot_id, locale=locale)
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
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_int(callback.data, 2)
    bot_id = _parse_cb_int(callback.data, 3)
    if chat_id is None or bot_id is None or bot_id <= 0:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repository, locale=locale)
    if not chat:
        return
    if not bot_manager.is_bot_active(bot_id):
        await callback.answer(t("adm.bots.err.target_offline", locale), show_alert=True)
        return
    membership_err = await _verify_bot_in_chat(bot_id, chat_id, locale=locale)
    if membership_err:
        await callback.answer(membership_err, show_alert=True)
        return
    r = redis_client or get_redis_client()
    await set_chat_assigned_bot_id(r, session_factory, chat_id, bot_id, chat_repo=chat_repository)
    await callback.answer(t("adm.bots.toast.assigned", locale))
    await _refresh_basic_settings(callback, session_factory, chat_id, chat_repository, locale=locale)


@admin_router.callback_query(F.data.startswith("adm:cbot_clear:"), SuperAdminFilter())
async def cb_admin_chat_bot_clear(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repository: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """清空群组手动绑定，恢复由首个到达的在线 Bot 自动分配。"""
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if not chat_id:
        await callback.answer(t("adm.bots.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repository, locale=locale)
    if not chat:
        return
    r = redis_client or get_redis_client()
    await set_chat_assigned_bot_id(r, session_factory, chat_id, None, chat_repo=chat_repository)
    await callback.answer(t("adm.bots.toast.auto_restored", locale))
    await _refresh_basic_settings(callback, session_factory, chat_id, chat_repository, locale=locale)
