"""控制台导航与群组设置面板回调。"""

import redis.asyncio as aioredis
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.utils.chat_status import set_chat_active, set_chat_ingestion_source
from src.db.redis import get_redis_client
from src.db.repositories import ChatRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.session import SessionFactory

from .keyboards import (
    _build_groups_keyboard,
    _build_proxy_chat_keyboard,
    _build_root_keyboard,
    _refresh_chat_menu,
    _render_root_text,
)
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id


@admin_router.callback_query(F.data == "adm:root", SuperAdminFilter())
async def cb_panel_root(callback: CallbackQuery, state: FSMContext) -> None:
    """回到控制台首页；顺带清理可能残留的文本输入状态"""
    await state.clear()
    await _edit_panel(callback, _render_root_text(), _build_root_keyboard())
    await callback.answer()


@admin_router.callback_query(F.data == "adm:groups", SuperAdminFilter())
async def cb_panel_groups(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository | None = None,
) -> None:
    await state.clear()
    repo = chat_repo or default_chat_repo
    async with session_factory() as session:
        chats = await repo.list_all_chats(session)
        kb = _build_groups_keyboard(chats) if chats else None
    if not kb:
        await _edit_panel(
            callback,
            "📋 当前暂无任何已记录的群组。\n\n请先将 Bot 添加到目标群组中。",
            InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")]]
            ),
        )
        await callback.answer()
        return
    await _edit_panel(callback, "📋 **已托管群组列表**\n\n点击进入群组设置面板：", kb)
    await callback.answer()


@admin_router.callback_query(F.data == "adm:proxy", SuperAdminFilter())
async def cb_panel_proxy_entry(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository | None = None,
) -> None:
    """控制台上的代理对话入口：复用群组选择键盘"""
    await state.clear()
    repo = chat_repo or default_chat_repo
    async with session_factory() as session:
        chats = await repo.list_all_chats(session)
        kb = _build_proxy_chat_keyboard(chats) if chats else None
    if not kb:
        await callback.answer("暂无可用群组，请先将 Bot 添加到目标群组", show_alert=True)
        return
    await _edit_panel(callback, "💬 **请选择要进入对话上下文的目标群组：**", kb)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:menu:"), SuperAdminFilter())
async def cb_chat_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    await _refresh_chat_menu(
        callback, session_factory, chat_id, chat_repo or default_chat_repo, redis_client
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:toggle_active:"), SuperAdminFilter())
async def cb_toggle_active(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, repo)
    if not chat:
        return
    new_active = not chat.is_active
    r = redis_client or get_redis_client()
    await set_chat_active(r, session_factory, chat_id, new_active, title=None, chat_repo=repo)
    await callback.answer("🟢 已启用" if new_active else "🔴 已停用")
    await _refresh_chat_menu(callback, session_factory, chat_id, repo, r)


@admin_router.callback_query(F.data.startswith("adm:toggle_source:"), SuperAdminFilter())
async def cb_toggle_source(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_repo: ChatRepository | None = None,
    redis_client: aioredis.Redis | None = None,
) -> None:
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    repo = chat_repo or default_chat_repo
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, repo)
    if not chat:
        return
    new_source = "userbot" if chat.ingestion_source == "bot" else "bot"
    r = redis_client or get_redis_client()
    await set_chat_ingestion_source(r, session_factory, chat_id, new_source, chat_repo=repo)
    await callback.answer(f"导入源已切换为 {new_source}")
    await _refresh_chat_menu(callback, session_factory, chat_id, repo, r)
