"""超管控制台：单群用户记忆与群公共常识管理回调及 FSM 输入处理器。"""

from __future__ import annotations

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.handlers.admin.user_memory_keyboards import (
    build_admin_group_memory_keyboard,
    build_admin_user_memory_keyboard,
    build_clear_inferred_confirm_keyboard,
    get_memory_mode_label,
    render_admin_group_memory_text,
    render_admin_user_memory_text,
)
from src.bot.handlers.admin.utils import (
    _edit_panel,
    _get_chat_or_alert,
    _parse_cb_chat_id,
    _send_panel_message,
)
from src.bot.handlers.group_memory import parse_group_memory_add_body
from src.bot.states import AdminUserMemoryInputState
from src.db.repositories import (
    ChatRepository,
    GroupMemoryRepository,
    UserMemoryRepository,
)
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import group_memory_repo as default_gm_repo
from src.db.repositories import user_memory_repo as default_um_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.user_memory.constants import (
    MAX_USER_MEMORY_DAILY_EXTRACT_LIMIT,
    MAX_USER_MEMORY_MAX_ITEMS,
    MIN_USER_MEMORY_MAX_ITEMS,
    USER_MEMORY_MODES,
    normalize_user_memory_mode,
)
from src.services.user_memory.service import UserMemoryService, user_memory_service


async def _refresh_umem_panel(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    c_repo: ChatRepository,
    um_repo: UserMemoryRepository,
    gm_repo: GroupMemoryRepository,
    *,
    prefix: str = "",
    locale: str | None = None,
) -> bool:
    eff_locale = locale or resolve_admin_locale(callback)
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, c_repo, locale=eff_locale)
    if not chat:
        return False
    async with session_factory() as session:
        stats = await um_repo.get_chat_stats(session, chat_id)
        group_count = await gm_repo.count_active(session, chat_id)
    text = render_admin_user_memory_text(chat, stats, group_count, locale=eff_locale)
    if prefix:
        text = f"{prefix}\n\n{text}"
    kb = build_admin_user_memory_keyboard(chat, group_count, locale=eff_locale)
    await _edit_panel(callback, text, kb, is_html=True)
    return True


async def _refresh_gmem_panel(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    c_repo: ChatRepository,
    gm_repo: GroupMemoryRepository,
    *,
    prefix: str = "",
    locale: str | None = None,
) -> bool:
    eff_locale = locale or resolve_admin_locale(callback)
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, c_repo, locale=eff_locale)
    if not chat:
        return False
    async with session_factory() as session:
        items = await gm_repo.list_active(session, chat_id)
    text = render_admin_group_memory_text(chat, items, locale=eff_locale)
    if prefix:
        text = f"{prefix}\n\n{text}"
    await _edit_panel(
        callback, text, build_admin_group_memory_keyboard(chat_id, items, locale=eff_locale), is_html=True
    )
    return True


@admin_router.callback_query(F.data.startswith("adm:umem:"), SuperAdminFilter())
async def cb_admin_umem_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
    gm_repo: GroupMemoryRepository = default_gm_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    if await _refresh_umem_panel(
        callback, session_factory, chat_id, chat_repo, um_repo, gm_repo, locale=locale
    ):
        await callback.answer()


def _parse_umem_mode_cb(data: str | None) -> tuple[int | None, str | None]:
    """解析 adm:umem_mode:<chat_id>[:<target_mode>] 回调，兼容旧版循环按钮与新版直选按钮。"""
    parts = (data or "").split(":")
    if len(parts) < 3:
        return None, None
    chat_id = _parse_cb_chat_id(f"adm:umem_mode:{parts[2]}")
    if chat_id is None:
        return None, None
    if len(parts) == 3:
        return chat_id, None
    target_mode = parts[3]
    if target_mode not in USER_MEMORY_MODES:
        return None, None
    return chat_id, target_mode


@admin_router.callback_query(F.data.startswith("adm:umem_mode:"), SuperAdminFilter())
async def cb_admin_umem_cycle_mode(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
    gm_repo: GroupMemoryRepository = default_gm_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id, explicit_target = _parse_umem_mode_cb(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo, locale=locale)
    if not chat:
        return
    cur = normalize_user_memory_mode(getattr(chat, "user_memory_mode", None))
    if explicit_target is not None:
        if explicit_target == cur:
            await callback.answer(
                t("adm.umem.toast.mode_unchanged", locale, mode=get_memory_mode_label(cur, locale))
            )
            return
        next_mode = explicit_target
    else:
        next_mode = USER_MEMORY_MODES[(USER_MEMORY_MODES.index(cur) + 1) % len(USER_MEMORY_MODES)]
    async with session_factory.begin() as session:
        await chat_repo.update_user_memory_config(session, chat_id, user_memory_mode=next_mode)
    label = get_memory_mode_label(next_mode, locale)
    toast = t("adm.umem.toast.mode_updated", locale, mode=label)
    if await _refresh_umem_panel(
        callback, session_factory, chat_id, chat_repo, um_repo, gm_repo, prefix=f"✅ {html.escape(toast)}", locale=locale
    ):
        await callback.answer(toast)


@admin_router.callback_query(F.data.startswith(("adm:umem_max:", "adm:umem_daily:")), SuperAdminFilter())
async def cb_admin_umem_prompt_number(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    is_max = (callback.data or "").startswith("adm:umem_max:")
    await state.clear()
    await state.set_state(
        AdminUserMemoryInputState.waiting_max_items
        if is_max
        else AdminUserMemoryInputState.waiting_daily_limit
    )
    await state.update_data(panel_chat_id=chat_id)
    hint = t("adm.umem.input.max_items" if is_max else "adm.umem.input.daily_limit", locale)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("common.btn.cancel_back", locale), callback_data=f"adm:umem:{chat_id}")]
        ]
    )
    await _edit_panel(callback, hint, kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:umem_clr:"), SuperAdminFilter())
async def cb_admin_umem_clear_prompt(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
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
        t("adm.umem.confirm_clear_inferred", locale, title=html.escape(chat.title or f"Chat {chat_id}")),
        build_clear_inferred_confirm_keyboard(chat_id, locale=locale),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:umem_clry:"), SuperAdminFilter())
async def cb_admin_umem_clear_confirm(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
    gm_repo: GroupMemoryRepository = default_gm_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        cleared = await um_repo.clear_chat_inferred_memories(session, chat_id)
    toast = t("adm.umem.toast.cleared_inferred", locale, count=cleared)
    if await _refresh_umem_panel(
        callback, session_factory, chat_id, chat_repo, um_repo, gm_repo, prefix=f"✅ {html.escape(toast)}", locale=locale
    ):
        await callback.answer(toast)


@admin_router.callback_query(F.data.startswith("adm:gmem:"), SuperAdminFilter())
async def cb_admin_gmem_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    gm_repo: GroupMemoryRepository = default_gm_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    if await _refresh_gmem_panel(callback, session_factory, chat_id, chat_repo, gm_repo, locale=locale):
        await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:gmem_add:"), SuperAdminFilter())
async def cb_admin_gmem_add_prompt(callback: CallbackQuery, state: FSMContext) -> None:
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    await state.clear()
    await state.set_state(AdminUserMemoryInputState.waiting_group_memory_add)
    await state.update_data(panel_chat_id=chat_id)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("common.btn.cancel_back", locale), callback_data=f"adm:gmem:{chat_id}")]
        ]
    )
    await _edit_panel(callback, t("adm.gmem.input.add", locale), kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:gmem_del:"), SuperAdminFilter())
async def cb_admin_gmem_delete(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    gm_repo: GroupMemoryRepository = default_gm_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":")
    if len(parts) < 4:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    try:
        chat_id, gid = int(parts[2]), int(parts[3])
    except ValueError:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        await gm_repo.soft_delete(session, chat_id, gid)
    toast = t("adm.gmem.toast.deleted", locale, id=gid)
    if await _refresh_gmem_panel(
        callback, session_factory, chat_id, chat_repo, gm_repo, prefix=f"✅ {html.escape(toast)}", locale=locale
    ):
        await callback.answer(toast)


@admin_router.callback_query(F.data.startswith("adm:gmem_clr:"), SuperAdminFilter())
async def cb_admin_gmem_clear(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    gm_repo: GroupMemoryRepository = default_gm_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        cleared = await gm_repo.clear_all(session, chat_id)
    toast = t("adm.gmem.toast.cleared", locale, count=cleared)
    if await _refresh_gmem_panel(
        callback, session_factory, chat_id, chat_repo, gm_repo, prefix=f"✅ {html.escape(toast)}", locale=locale
    ):
        await callback.answer(toast)


async def _handle_numeric_setting_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    *,
    field_name: str,
    min_val: int,
    max_val: int,
    chat_repo: ChatRepository,
    um_repo: UserMemoryRepository,
    gm_repo: GroupMemoryRepository,
) -> None:
    locale = resolve_admin_locale(message)
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    if not isinstance(chat_id, int):
        await state.clear()
        return
    try:
        val = int((message.text or "").strip())
    except ValueError:
        val = min_val - 1
    if val < min_val or val > max_val:
        await _send_panel_message(
            message.bot,
            message.chat.id,
            t("adm.umem.input.invalid_range", locale, min_val=min_val, max_val=max_val),
            is_html=False,
        )
        return
    await state.clear()
    async with session_factory.begin() as session:
        await chat_repo.update_user_memory_config(session, chat_id, **{field_name: val})
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, chat_id)
        stats = await um_repo.get_chat_stats(session, chat_id)
        group_count = await gm_repo.count_active(session, chat_id)
    if chat is None:
        return
    body = f"{t('adm.umem.input.saved', locale)}\n\n" + render_admin_user_memory_text(
        chat, stats, group_count, locale=locale
    )
    await _send_panel_message(
        message.bot,
        message.chat.id,
        body,
        reply_markup=build_admin_user_memory_keyboard(chat, group_count, locale=locale),
        is_html=True,
    )


@admin_router.message(AdminUserMemoryInputState.waiting_max_items, SuperAdminFilter(), F.chat.type == "private")
async def handle_umem_max_items_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
    gm_repo: GroupMemoryRepository = default_gm_repo,
) -> None:
    await _handle_numeric_setting_input(
        message,
        state,
        session_factory,
        field_name="user_memory_max_items",
        min_val=MIN_USER_MEMORY_MAX_ITEMS,
        max_val=MAX_USER_MEMORY_MAX_ITEMS,
        chat_repo=chat_repo,
        um_repo=um_repo,
        gm_repo=gm_repo,
    )


@admin_router.message(AdminUserMemoryInputState.waiting_daily_limit, SuperAdminFilter(), F.chat.type == "private")
async def handle_umem_daily_limit_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    um_repo: UserMemoryRepository = default_um_repo,
    gm_repo: GroupMemoryRepository = default_gm_repo,
) -> None:
    await _handle_numeric_setting_input(
        message,
        state,
        session_factory,
        field_name="user_memory_daily_extract_limit",
        min_val=0,
        max_val=MAX_USER_MEMORY_DAILY_EXTRACT_LIMIT,
        chat_repo=chat_repo,
        um_repo=um_repo,
        gm_repo=gm_repo,
    )


@admin_router.message(
    AdminUserMemoryInputState.waiting_group_memory_add, SuperAdminFilter(), F.chat.type == "private"
)
async def handle_gmem_add_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    gm_repo: GroupMemoryRepository = default_gm_repo,
    service: UserMemoryService = user_memory_service,
) -> None:
    locale = resolve_admin_locale(message)
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")
    if not isinstance(chat_id, int):
        await state.clear()
        return
    cat, content = parse_group_memory_add_body(message.text or "")
    actor_id = message.from_user.id if message.from_user else None
    async with session_factory.begin() as session:
        created, err = await service.add_group_memory(
            session, chat_id=chat_id, content=content, category=cat, created_by_user_id=actor_id
        )
    if err or created is None:
        await _send_panel_message(
            message.bot,
            message.chat.id,
            t("adm.gmem.err.add_failed", locale, reason=html.escape(err or "unknown")),
            is_html=True,
        )
        return
    await state.clear()
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, chat_id)
        items = await gm_repo.list_active(session, chat_id)
    if chat is None:
        return
    prefix = f"✅ {html.escape(t('adm.gmem.toast.added', locale, id=created.id))}"
    body = f"{prefix}\n\n{render_admin_group_memory_text(chat, items, locale=locale)}"
    await _send_panel_message(
        message.bot,
        message.chat.id,
        body,
        reply_markup=build_admin_group_memory_keyboard(chat_id, items, locale=locale),
        is_html=True,
    )
