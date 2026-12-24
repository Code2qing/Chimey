"""控制台导航、语言快捷切换与群组设置面板回调。"""

import logging

import redis.asyncio as aioredis
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.commands import setup_bot_commands
from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.manager import bot_manager
from src.bot.utils.chat_status import (
    set_chat_active,
    set_chat_ingestion_source,
    set_chat_language,
)
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory
from src.i18n import (
    LOCALE_EN,
    LOCALE_ZH_CN,
    get_locale_display_name,
    normalize_locale,
    resolve_admin_locale,
    t,
)
from src.services.global_config import GlobalConfigStore, global_config_store

from .keyboards import (
    _build_chat_lang_menu_keyboard,
    _build_groups_keyboard,
    _build_proxy_chat_keyboard,
    _build_root_keyboard,
    _load_root_overview,
    _refresh_basic_settings,
    _refresh_chat_menu,
    _render_chat_lang_menu_text,
    _render_groups_text,
    _render_proxy_chats_text,
    _render_root_text,
)
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id

logger = logging.getLogger("chimey.admin.panel")

_VALID_GROUP_FILTERS = ("all", "active", "inactive")


def _parse_groups_callback(data: str | None) -> tuple[str, int]:
    """解析 `adm:groups` 或 `adm:groups:{filter}:{page}` 回调参数。"""
    parts = (data or "").split(":")
    status_filter = parts[2] if len(parts) > 2 and parts[2] in _VALID_GROUP_FILTERS else "all"
    try:
        page = max(0, int(parts[3])) if len(parts) > 3 else 0
    except ValueError:
        page = 0
    return status_filter, page


def _parse_proxy_page_callback(data: str | None) -> int:
    """解析 `adm:proxy` 或 `adm:proxy:p:{page}` 回调页码。"""
    parts = (data or "").split(":")
    if len(parts) > 3 and parts[2] == "p":
        try:
            return max(0, int(parts[3]))
        except ValueError:
            return 0
    return 0


async def _refresh_live_bot_commands_safe(fallback_bot) -> None:
    """语言切换后尽力刷新在线 Bot 默认快捷命令菜单。"""
    bots = list(bot_manager.get_all_bots())
    if not bots and fallback_bot is not None:
        bots = [fallback_bot]
    for bot in bots:
        try:
            await setup_bot_commands(bot)
        except Exception as exc:
            logger.debug("刷新 Bot 多语言命令菜单异常: %s", exc)


@admin_router.callback_query(F.data == "adm:noop", SuperAdminFilter())
async def cb_panel_noop(callback: CallbackQuery) -> None:
    """分页指示器等占位按钮：静默响应。"""
    await callback.answer()


@admin_router.callback_query(F.data == "adm:root", SuperAdminFilter())
async def cb_panel_root(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory | None = None,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """回到控制台首页；顺带清理可能残留的文本输入状态。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    total_chats, active_chats, active_bots, has_main_model = await _load_root_overview(
        session_factory, chat_repo=chat_repo
    )
    await _edit_panel(
        callback,
        _render_root_text(
            total_chats,
            active_chats,
            active_bots,
            has_main_model=has_main_model,
            locale=locale,
        ),
        _build_root_keyboard(locale=locale),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data == "adm:lang_toggle", SuperAdminFilter())
async def cb_panel_lang_toggle(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """控制台首页一键切换全局默认界面语言（简体中文 ⇄ English）。"""
    await state.clear()
    current = resolve_admin_locale(callback, config_store=config_store)
    target_choice = "en" if current == LOCALE_ZH_CN else "zh-cn"
    await config_store.set_value(
        session_factory, "default_language", target_choice, locale=current
    )
    new_locale = normalize_locale(target_choice) or LOCALE_ZH_CN
    await _refresh_live_bot_commands_safe(getattr(callback, "bot", None))

    total_chats, active_chats, active_bots, has_main_model = await _load_root_overview(
        session_factory, chat_repo=chat_repo
    )
    await _edit_panel(
        callback,
        _render_root_text(
            total_chats,
            active_chats,
            active_bots,
            has_main_model=has_main_model,
            locale=new_locale,
        ),
        _build_root_keyboard(locale=new_locale),
        is_html=True,
    )
    await callback.answer(
        t("adm.toast.lang_switched", new_locale, lang=get_locale_display_name(new_locale))
    )


@admin_router.callback_query(
    (F.data == "adm:groups") | F.data.startswith("adm:groups:"),
    SuperAdminFilter(),
)
async def cb_panel_groups(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """群组列表面板（支持按状态筛选与分页浏览）。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    status_filter, page = _parse_groups_callback(callback.data)
    async with session_factory() as session:
        chats = await chat_repo.list_all_chats(session)
    if not chats:
        await _edit_panel(
            callback,
            t("adm.groups.empty", locale),
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=t("adm.btn.back_root", locale), callback_data="adm:root")]
                ]
            ),
            is_html=True,
        )
        await callback.answer()
        return
    await _edit_panel(
        callback,
        _render_groups_text(chats, status_filter=status_filter, locale=locale),
        _build_groups_keyboard(chats, status_filter=status_filter, page=page, locale=locale),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(
    (F.data == "adm:proxy") | F.data.startswith("adm:proxy:p:"),
    SuperAdminFilter(),
)
async def cb_panel_proxy_entry(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """控制台上的代理对话入口：复用分页群组选择键盘。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    page = _parse_proxy_page_callback(callback.data)
    async with session_factory() as session:
        chats = await chat_repo.list_all_chats(session)
    if not chats:
        await callback.answer(t("adm.proxy.no_groups", locale), show_alert=True)
        return
    await _edit_panel(
        callback,
        _render_proxy_chats_text(chats, locale=locale),
        _build_proxy_chat_keyboard(chats, page=page, locale=locale),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:menu:"), SuperAdminFilter())
async def cb_chat_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    if await _refresh_chat_menu(
        callback, session_factory, chat_id, chat_repo, redis_client, locale=locale
    ):
        await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:basic:"), SuperAdminFilter())
async def cb_basic_settings(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """进入「⚙️ 基础设置」二级子面板（时区、语言、导入源、负责 Bot）。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    if await _refresh_basic_settings(callback, session_factory, chat_id, chat_repo, locale=locale):
        await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:langmenu:"), SuperAdminFilter())
async def cb_chat_lang_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """打开单群语言选择菜单。"""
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
        _render_chat_lang_menu_text(chat, locale=locale),
        _build_chat_lang_menu_keyboard(chat, locale=locale),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:setlang:"), SuperAdminFilter())
async def cb_chat_set_lang(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    """设置单群语言覆写（auto=跟随全局 / zh-CN / en）。"""
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":", 3)
    chat_id = _parse_cb_chat_id(callback.data)
    raw_choice = parts[3] if len(parts) > 3 else ""
    if chat_id is None or raw_choice not in ("auto", LOCALE_ZH_CN, LOCALE_EN):
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return
    target_lang = None if raw_choice == "auto" else raw_choice
    r = redis_client or get_redis_client()
    await set_chat_language(r, session_factory, chat_id, target_lang, title=None, chat_repo=chat_repo)
    label = (
        t("common.lang.follow_global", locale)
        if target_lang is None
        else get_locale_display_name(target_lang)
    )
    await callback.answer(t("adm.lang.toast.updated", locale, label=label))
    await _refresh_basic_settings(callback, session_factory, chat_id, chat_repo, locale=locale)


@admin_router.callback_query(F.data.startswith("adm:toggle_active:"), SuperAdminFilter())
async def cb_toggle_active(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return
    new_active = not chat.is_active
    r = redis_client or get_redis_client()
    await set_chat_active(r, session_factory, chat_id, new_active, title=None, chat_repo=chat_repo)
    await callback.answer(
        t("adm.chat.toast.active_on", locale) if new_active else t("adm.chat.toast.active_off", locale)
    )
    await _refresh_chat_menu(callback, session_factory, chat_id, chat_repo, r, locale=locale)


@admin_router.callback_query(F.data.startswith("adm:toggle_source:"), SuperAdminFilter())
async def cb_toggle_source(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return
    new_source = "userbot" if chat.ingestion_source == "bot" else "bot"
    r = redis_client or get_redis_client()
    await set_chat_ingestion_source(r, session_factory, chat_id, new_source, chat_repo=chat_repo)
    await callback.answer(t("adm.chat.toast.source_switched", locale, source=new_source))
    await _refresh_basic_settings(callback, session_factory, chat_id, chat_repo, locale=locale)
