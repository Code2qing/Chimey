"""群组人设设置：选择预设人设、手动文本输入与一键恢复默认。"""

import redis.asyncio as aioredis
from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPanelInputState
from src.bot.utils.sender import markdown_to_telegram_html, safe_send_message
from src.db.repositories import ChatRepository, PersonaPresetRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import persona_repo as default_persona_repo
from src.db.session import SessionFactory
from src.services.persona import format_prompt_preview, resolve_chat_persona

from .group_keyboards import _build_prompt_menu_keyboard, _render_prompt_menu_text
from .keyboards import _build_chat_menu_keyboard, _get_chat_menu_bundle, _refresh_chat_menu
from .persona_keyboards import (
    _build_group_preset_picker_keyboard,
    _render_group_preset_picker_text,
)
from .utils import _edit_panel, _get_chat_or_alert, _parse_cb_chat_id


def _parse_int_part(data: str | None, index: int) -> int | None:
    if not data:
        return None
    parts = data.split(":")
    if len(parts) <= index:
        return None
    try:
        return int(parts[index])
    except ValueError:
        return None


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
    await _edit_panel(callback, _render_prompt_menu_text(chat), _build_prompt_menu_keyboard(chat))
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
    chat_id = _parse_int_part(callback.data, 2)
    page = max(0, _parse_int_part(callback.data, 3) or 0)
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
    """为群组绑定指定预设人设（自动清空原有手动自定义人设）。"""
    await state.clear()
    chat_id = _parse_int_part(callback.data, 2)
    preset_id = _parse_int_part(callback.data, 3)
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
    async with session_factory.begin() as session:
        await chat_repo.update_persona_preset(session, chat_id=chat_id, persona_preset_id=preset_id)
    refreshed = await _get_chat_or_alert(callback, session_factory, chat_id, chat_repo)
    if refreshed:
        await _edit_panel(
            callback, _render_prompt_menu_text(refreshed), _build_prompt_menu_keyboard(refreshed)
        )
    await callback.answer(f"已绑定预设「{preset.name}」")


@admin_router.callback_query(F.data.startswith("adm:prompt:"), SuperAdminFilter())
async def cb_prompt_input(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
) -> None:
    """进入人设文本输入状态"""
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
        current = f"\n\n当前手动人设：\n> {format_prompt_preview(persona_state.prompt)}"
    elif persona_state.mode == "preset" and persona_state.preset_name:
        current = f"\n\n当前绑定预设：**{persona_state.preset_name}**（手动输入后将解除预设绑定并锁定群内修改）。"
    else:
        current = "\n\n当前为默认人设（未自定义）。"
    await _edit_panel(
        callback,
        f"✏️ **设置群组手动人设**{current}\n\n请直接发送新的人设文本。\n发送 /cancel 可取消。",
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔙 返回", callback_data=f"adm:promptmenu:{chat_id}")]
            ]
        ),
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:prompt_clear:"), SuperAdminFilter())
async def cb_prompt_clear(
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
    await safe_send_message(bot, reply_chat_id, f"✅ 群组 `{chat_id}` 的人设已更新。")
    chat, menu_text, llm_model = await _get_chat_menu_bundle(
        session_factory, chat_id, repo, redis_client
    )
    if chat:
        await bot.send_message(
            chat_id=reply_chat_id,
            text=markdown_to_telegram_html(menu_text),
            parse_mode="HTML",
            reply_markup=_build_chat_menu_keyboard(chat, llm_model=llm_model),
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
    new_prompt = (message.text or "").strip()

    if not chat_id:
        await state.clear()
        await safe_send_message(bot, message.chat.id, "⚠️ 输入状态已失效，请重新操作。")
        return
    if not new_prompt:
        await safe_send_message(
            bot,
            message.chat.id,
            "⚠️ 人设文本为空，请重新发送，或发送 /cancel 取消。",
            reply_to_message_id=message.message_id,
        )
        return  # 保持在输入状态，允许重试

    async with session_factory.begin() as session:
        await chat_repo.update_system_prompt(session, chat_id=chat_id, system_prompt=new_prompt)
    await state.clear()
    await _reply_prompt_updated(bot, message.chat.id, session_factory, chat_id, chat_repo, redis_client)
