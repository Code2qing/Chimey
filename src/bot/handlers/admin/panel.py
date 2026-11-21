"""控制台导航与群组设置面板回调。"""

import redis.asyncio as aioredis
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.utils.chat_status import set_chat_active, set_chat_ingestion_source
from src.db.redis import get_redis_client
from src.db.repositories import BotRepository, ChatRepository
from src.db.repositories import bot_repo as default_bot_repo
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory

from .keyboards import (
    _build_groups_keyboard,
    _build_proxy_chat_keyboard,
    _build_root_keyboard,
    _load_root_overview,
    _refresh_basic_settings,
    _refresh_chat_menu,
    _render_groups_text,
    _render_proxy_chats_text,
    _render_root_text,
)
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id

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
    bot_repo: BotRepository = default_bot_repo,
) -> None:
    """回到控制台首页；顺带清理可能残留的文本输入状态。"""
    await state.clear()
    total_chats, active_chats, active_bots = await _load_root_overview(
        session_factory, chat_repo=chat_repo, bot_repo=bot_repo
    )
    await _edit_panel(
        callback,
        _render_root_text(total_chats, active_chats, active_bots),
        _build_root_keyboard(),
        is_html=True,
    )
    await callback.answer()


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
    status_filter, page = _parse_groups_callback(callback.data)
    async with session_factory() as session:
        chats = await chat_repo.list_all_chats(session)
    if not chats:
        await _edit_panel(
            callback,
            "📋 当前暂无任何已记录的群组。\n\n请先将 Bot 添加到目标群组中。",
            InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")]]
            ),
            is_html=True,
        )
        await callback.answer()
        return
    await _edit_panel(
        callback,
        _render_groups_text(chats, status_filter=status_filter),
        _build_groups_keyboard(chats, status_filter=status_filter, page=page),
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
    page = _parse_proxy_page_callback(callback.data)
    async with session_factory() as session:
        chats = await chat_repo.list_all_chats(session)
    if not chats:
        await callback.answer("暂无可用群组，请先将 Bot 添加到目标群组", show_alert=True)
        return
    await _edit_panel(
        callback,
        _render_proxy_chats_text(chats),
        _build_proxy_chat_keyboard(chats, page=page),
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
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    if await _refresh_chat_menu(
        callback, session_factory, chat_id, chat_repo, redis_client
    ):
        await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:basic:"), SuperAdminFilter())
async def cb_basic_settings(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    bot_repo: BotRepository = default_bot_repo,
) -> None:
    """进入「⚙️ 基础设置」二级子面板（时区、导入源、负责 Bot）。"""
    await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    if await _refresh_basic_settings(callback, session_factory, chat_id, chat_repo, bot_repo):
        await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:toggle_active:"), SuperAdminFilter())
async def cb_toggle_active(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return
    new_active = not chat.is_active
    r = redis_client or get_redis_client()
    await set_chat_active(r, session_factory, chat_id, new_active, title=None, chat_repo=chat_repo)
    await callback.answer("🟢 已启用" if new_active else "🔴 已停用")
    await _refresh_chat_menu(callback, session_factory, chat_id, chat_repo, r)


@admin_router.callback_query(F.data.startswith("adm:toggle_source:"), SuperAdminFilter())
async def cb_toggle_source(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
    bot_repo: BotRepository = default_bot_repo,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return
    new_source = "userbot" if chat.ingestion_source == "bot" else "bot"
    r = redis_client or get_redis_client()
    await set_chat_ingestion_source(r, session_factory, chat_id, new_source, chat_repo=chat_repo)
    await callback.answer(f"导入源已切换为 {new_source}")
    await _refresh_basic_settings(callback, session_factory, chat_id, chat_repo, bot_repo)
