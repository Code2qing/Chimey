"""群组人设设置：选择预设人设、手动文本输入与一键恢复默认。"""

import html

import redis.asyncio as aioredis
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.exc import IntegrityError

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPanelInputState
from src.bot.utils.sender import safe_send_message
from src.db.repositories import ChatRepository, PersonaPresetRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import persona_repo as default_persona_repo
from src.db.session import SessionFactory
from src.services.persona import (
    PERSONA_PROMPT_MAX_LEN,
    PersonaValidationError,
    format_prompt_preview,
    resolve_chat_persona,
    validate_persona_prompt,
)

from .group_keyboards import _build_prompt_menu_keyboard, _render_prompt_menu_text
from .keyboards import _build_chat_menu_keyboard, _get_chat_menu_bundle, _refresh_chat_menu
from .persona_keyboards import (
    _build_group_preset_picker_keyboard,
    _render_group_preset_picker_text,
)
from .utils import (
    _edit_panel,
    _get_chat_or_alert,
    _parse_cb_chat_id,
    _parse_cb_int,
    _send_panel_message,
)


@admin_router.callback_query(F.data.startswith("adm:promptmenu:"), SuperAdminFilter())
async def cb_prompt_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """打开「🎭 人设配置」二级子面板（查看当前人设、选择预设、手动输入或恢复默认）。"""
    await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return
    await _edit_panel(
        callback, _render_prompt_menu_text(chat), _build_prompt_menu_keyboard(chat), is_html=True
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:prompt_presets:"), SuperAdminFilter())
async def cb_prompt_preset_list(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """为群组选择预设人设（分页列表）。"""
    await state.clear()
    chat_id = _parse_cb_int(callback.data, 2)
    page = max(0, _parse_cb_int(callback.data, 3) or 0)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, chat_id)
        if not chat:
            await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
            return
        presets = await persona_repo.list_presets(session)
    await _edit_panel(
        callback,
        _render_group_preset_picker_text(chat, presets),
        _build_group_preset_picker_keyboard(chat, presets, page=page),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:prompt_setpreset:"), SuperAdminFilter())
async def cb_prompt_set_preset(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """为群组绑定指定预设人设（自动清空原有手动自定义人设，并兜底处理并发删除）。"""
    await state.clear()
    chat_id = _parse_cb_int(callback.data, 2)
    preset_id = _parse_cb_int(callback.data, 3)
    if chat_id is None or preset_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, chat_id)
        preset = await persona_repo.get_preset(session, preset_id)
    if not chat:
        await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
        return
    if not preset:
        await callback.answer("该预设人设已不存在", show_alert=True)
        return
    try:
        # 超管后台绑定有意走无条件更新以覆盖群内状态（含自定义锁）
        async with session_factory.begin() as session:
            await chat_repo.update_persona_preset(
                session, chat_id=chat_id, persona_preset_id=preset_id
            )
    except IntegrityError:
        async with session_factory() as session:
            latest_chat = await chat_repo.get_chat(session, chat_id)
            presets = await persona_repo.list_presets(session)
        if latest_chat:
            await _edit_panel(
                callback,
                _render_group_preset_picker_text(latest_chat, presets),
                _build_group_preset_picker_keyboard(latest_chat, presets, page=0),
                is_html=True,
            )
        await callback.answer("该预设人设已不存在，列表已刷新", show_alert=True)
        return
    refreshed = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not refreshed:
        return
    await _edit_panel(
        callback,
        _render_prompt_menu_text(refreshed),
        _build_prompt_menu_keyboard(refreshed),
        is_html=True,
    )
    await callback.answer(f"已绑定预设「{preset.name}」")


@admin_router.callback_query(F.data.startswith("adm:prompt:"), SuperAdminFilter())
async def cb_prompt_input(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """进入人设文本输入状态。"""
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return

    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_prompt)
    await state.update_data(panel_chat_id=chat_id)
    persona_state = resolve_chat_persona(chat)
    if persona_state.mode == "custom" and persona_state.prompt:
        safe_preview = html.escape(format_prompt_preview(persona_state.prompt))
        current = f"\n\n当前手动人设：\n<blockquote>{safe_preview}</blockquote>"
    elif persona_state.mode == "preset" and persona_state.preset_name:
        safe_name = html.escape(persona_state.preset_name)
        current = f"\n\n当前绑定预设：<b>{safe_name}</b>（手动输入后将解除预设绑定并锁定群内修改）。"
    else:
        current = "\n\n当前为默认人设（未自定义）。"
    await _edit_panel(
        callback,
        f"✏️ <b>设置群组手动人设</b>{current}\n\n"
        f"请直接发送新的人设文本（不超过 {PERSONA_PROMPT_MAX_LEN} 字符）。\n"
        "发送 /cancel 可取消。",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:promptmenu:{chat_id}")]
            ]
        ),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:prompt_clear:"), SuperAdminFilter())
async def cb_prompt_clear(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    if state is not None:
        await state.clear()
    chat_id = _parse_cb_chat_id(callback.data)
    if chat_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    chat = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if not chat:
        return
    async with session_factory.begin() as session:
        await chat_repo.update_system_prompt(session, chat_id=chat_id, system_prompt=None)
    await callback.answer("已恢复系统默认人设")
    await _refresh_chat_menu(callback, session_factory, chat_id, chat_repo, redis_client)


async def _reply_prompt_updated(
    bot,
    reply_chat_id: int,
    session_factory: SessionFactory,
    chat_id: int,
    repo: ChatRepository,
    redis_client: aioredis.Redis | None,
) -> None:
    await _send_panel_message(
        bot,
        reply_chat_id,
        f"✅ 群组 <code>{chat_id}</code> 的人设已更新。",
        is_html=True,
    )
    chat, menu_text, llm_model, tts_enabled = await _get_chat_menu_bundle(
        session_factory, chat_id, repo, redis_client
    )
    if chat:
        await _send_panel_message(
            bot,
            reply_chat_id,
            menu_text,
            reply_markup=_build_chat_menu_keyboard(
                chat, llm_model=llm_model, tts_enabled=tts_enabled
            ),
            is_html=True,
        )


@admin_router.message(
    AdminPanelInputState.waiting_prompt,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_prompt_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    redis_client: aioredis.Redis | None = None,
) -> None:
    bot = message.bot
    data = await state.get_data()
    chat_id = data.get("panel_chat_id")

    if not chat_id:
        await state.clear()
        await safe_send_message(
            bot, message.chat.id, "⚠️ 输入状态已失效，请重新操作。", parse_mode=None
        )
        return
    try:
        new_prompt = validate_persona_prompt(message.text)
    except PersonaValidationError as exc:
        await safe_send_message(
            bot,
            message.chat.id,
            f"⚠️ {exc} 请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
            parse_mode=None,
        )
        return  # 保持在输入状态，允许重试

    async with session_factory.begin() as session:
        await chat_repo.update_system_prompt(session, chat_id=chat_id, system_prompt=new_prompt)
    await state.clear()
    await _reply_prompt_updated(bot, message.chat.id, session_factory, chat_id, chat_repo, redis_client)
