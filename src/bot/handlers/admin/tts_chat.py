"""超管私聊控制台：按群「🔊 语音设置」子面板与「🎭 预设人设默认音色绑定」回调处理器。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.exc import IntegrityError

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminTTSInputState
from src.db.repositories import ChatRepository, PersonaPresetRepository
from src.db.repositories import chat_repo as default_chat_repo
from src.db.repositories import persona_repo as default_persona_repo
from src.db.repositories.tts import TTSRepository
from src.db.repositories.tts import tts_repo as default_tts_repo
from src.db.session import SessionFactory
from src.services.tts import describe_effective_voice

from .persona_inputs import load_preset_detail
from .persona_keyboards import _build_preset_detail_keyboard, _render_preset_detail_text
from .tts_keyboards import (
    _build_chat_tts_keyboard,
    _build_tts_voice_picker_keyboard,
    _render_chat_tts_text,
)
from .tts_voices import clear_tts_state_safe as _clear_state_safe
from .tts_voices import send_tts_voice_preview
from .utils import _edit_panel, _parse_cb_chat_id, _parse_cb_int


async def _refresh_chat_tts_panel(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    chat_id: int,
    c_repo: ChatRepository,
    t_repo: TTSRepository,
) -> bool:
    async with session_factory() as session:
        chat = await c_repo.get_chat(session, chat_id)
        if not chat:
            text, kb = None, None
        else:
            global_cfg, chat_cfg = await t_repo.get_effective_configs(session, chat_id)
            text = _render_chat_tts_text(chat, global_cfg, chat_cfg)
            kb = _build_chat_tts_keyboard(chat, global_cfg, chat_cfg)
    if text is None or kb is None:
        await callback.answer(f"未找到群组 {chat_id} 的记录", show_alert=True)
        return False
    await _edit_panel(callback, text, kb, is_html=True)
    return True


@admin_router.callback_query(F.data.startswith("adm:ttsmenu:"), SuperAdminFilter())
async def cb_chat_tts_menu(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    chat_repo: ChatRepository = default_chat_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await state.clear()
    cid = _parse_cb_chat_id(callback.data)
    if cid is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    if await _refresh_chat_tts_panel(callback, session_factory, cid, chat_repo, tts_repository):
        await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttstoggle:"), SuperAdminFilter())
async def cb_chat_tts_toggle(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    chat_repo: ChatRepository = default_chat_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await _clear_state_safe(state)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    async with session_factory.begin() as session:
        cfg = await tts_repository.get_chat_config(session, cid)
        new_state = not bool(cfg and cfg.enabled)
        await tts_repository.upsert_chat_config(session, cid, enabled=new_state)
    await _refresh_chat_tts_panel(callback, session_factory, cid, chat_repo, tts_repository)
    await callback.answer(f"本群语音回复已{'开启' if new_state else '关闭'}")


@admin_router.callback_query(F.data.startswith("adm:ttschat_voice:"), SuperAdminFilter())
async def cb_chat_tts_voice_picker(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await _clear_state_safe(state)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    page = max(0, _parse_cb_int(callback.data, 3) or 0)
    async with session_factory() as session:
        chat_cfg = await tts_repository.get_chat_config(session, cid)
        voices = await tts_repository.list_voices(session)
    kb = _build_tts_voice_picker_keyboard(
        voices,
        select_prefix=f"adm:ttschat_setv:{cid}",
        current_voice_id=chat_cfg.voice_id if chat_cfg else None,
        clear_callback=f"adm:ttschat_clearv:{cid}",
        back_callback=f"adm:ttsmenu:{cid}",
        page=page,
        page_prefix=f"adm:ttschat_voice:{cid}",
    )
    await _edit_panel(
        callback, "🎙️ <b>为本群指定专属音色</b>（将覆盖人设与全局默认）：", kb, is_html=True
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttschat_setv:"), SuperAdminFilter())
async def cb_chat_tts_set_voice(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    chat_repo: ChatRepository = default_chat_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await _clear_state_safe(state)
    cid = _parse_cb_int(callback.data, 2)
    vid = _parse_cb_int(callback.data, 3)
    if cid is None or vid is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    found = False
    try:
        async with session_factory.begin() as session:
            if await tts_repository.get_voice(session, vid) is not None:
                await tts_repository.upsert_chat_config(session, cid, voice_id=vid)
                found = True
    except IntegrityError:
        found = False
    if not found:
        await callback.answer("音色不存在或已被删除", show_alert=True)
        return
    await _refresh_chat_tts_panel(callback, session_factory, cid, chat_repo, tts_repository)
    await callback.answer("已设置本群专属音色")


@admin_router.callback_query(F.data.startswith("adm:ttschat_clearv:"), SuperAdminFilter())
async def cb_chat_tts_clear_voice(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    chat_repo: ChatRepository = default_chat_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await _clear_state_safe(state)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    async with session_factory.begin() as session:
        await tts_repository.upsert_chat_config(session, cid, voice_id=None)
    await _refresh_chat_tts_panel(callback, session_factory, cid, chat_repo, tts_repository)
    await callback.answer("已恢复按人设/全局继承音色")


@admin_router.callback_query(F.data.startswith("adm:ttschat_cfg:"), SuperAdminFilter())
async def cb_chat_tts_cfg_start(callback: CallbackQuery, state: FSMContext) -> None:
    parts = (callback.data or "").split(":", 3)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None or len(parts) < 4 or parts[3] not in ("auto", "explicit"):
        await callback.answer("参数解析失败", show_alert=True)
        return
    field = parts[3]
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action=f"chat_cfg_{field}", chat_id=cid)
    hint = (
        "请输入本群<b>短文本自动触发阈值</b>（整数，<code>0</code> 仅开启主动模式，发送 <code>-</code> 恢复继承全局）："
        if field == "auto"
        else "请输入本群<b>主动请求语音最大字数上限</b>（正整数，发送 <code>-</code> 恢复继承全局）："
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 取消返回", callback_data=f"adm:ttsmenu:{cid}")]]
    )
    await _edit_panel(
        callback, f"📏 <b>修改群组语音阈值</b>\n\n{hint}\n\n发送 /cancel 可取消。", kb, is_html=True
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttschat_test:"), SuperAdminFilter())
async def cb_chat_tts_preview(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    chat_repo: ChatRepository = default_chat_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await _clear_state_safe(state)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None or callback.message is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, cid)
        global_cfg, chat_cfg = await tts_repository.get_effective_configs(session, cid)
    voice, _ = describe_effective_voice(chat_cfg, chat, global_cfg)
    if voice is None:
        await callback.answer("当前群组尚未解析到可用音色，请先配置全局/人设/群音色。", show_alert=True)
        return
    await callback.answer("🔊 正在合成群组当前生效音色…")
    await send_tts_voice_preview(callback, voice, title_prefix="群组音色试听")


@admin_router.callback_query(F.data.startswith("adm:persona:tts:"), SuperAdminFilter())
async def cb_persona_tts_picker(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    persona_repo: PersonaPresetRepository = default_persona_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await _clear_state_safe(state)
    preset_id = _parse_cb_int(callback.data, 3)
    if preset_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    page = max(0, _parse_cb_int(callback.data, 4) or 0)
    async with session_factory() as session:
        preset = await persona_repo.get_preset(session, preset_id)
        voices = await tts_repository.list_voices(session)
    if preset is None:
        await callback.answer("预设人设不存在", show_alert=True)
        return
    kb = _build_tts_voice_picker_keyboard(
        voices,
        select_prefix=f"adm:persona:settts:{preset_id}",
        current_voice_id=getattr(preset, "tts_voice_id", None),
        clear_callback=f"adm:persona:cleartts:{preset_id}",
        back_callback=f"adm:persona:view:{preset_id}",
        clear_label="🗑️ 取消人设音色绑定",
        page=page,
        page_prefix=f"adm:persona:tts:{preset_id}",
    )
    await _edit_panel(
        callback,
        f"🔊 <b>为预设人设「{html.escape(preset.name)}」绑定默认音色</b>：",
        kb,
        is_html=True,
    )
    await callback.answer()


async def _update_persona_voice_and_refresh(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository,
    preset_id: int,
    voice_id: int | None,
    toast: str,
    tts_repository: TTSRepository | None = None,
) -> None:
    try:
        async with session_factory.begin() as session:
            if voice_id is not None and tts_repository is not None:
                if await tts_repository.get_voice(session, voice_id) is None:
                    updated = "missing_voice"
                else:
                    updated = await persona_repo.update_preset(session, preset_id, tts_voice_id=voice_id)
            else:
                updated = await persona_repo.update_preset(session, preset_id, tts_voice_id=voice_id)
    except IntegrityError:
        await callback.answer("音色已被删除，请刷新重试", show_alert=True)
        return
    if updated == "missing_voice":
        await callback.answer("音色不存在或已被删除", show_alert=True)
        return
    if updated is None:
        await callback.answer("预设人设不存在", show_alert=True)
        return
    preset, bound_count = await load_preset_detail(session_factory, persona_repo, preset_id)
    if preset is not None:
        await _edit_panel(
            callback,
            _render_preset_detail_text(preset, bound_count),
            _build_preset_detail_keyboard(preset.id),
            is_html=True,
        )
    await callback.answer(toast)


@admin_router.callback_query(F.data.startswith("adm:persona:settts:"), SuperAdminFilter())
async def cb_persona_set_tts(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    persona_repo: PersonaPresetRepository = default_persona_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await _clear_state_safe(state)
    preset_id = _parse_cb_int(callback.data, 3)
    vid = _parse_cb_int(callback.data, 4)
    if preset_id is None or vid is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    await _update_persona_voice_and_refresh(
        callback,
        session_factory,
        persona_repo,
        preset_id,
        vid,
        "已绑定人设默认音色",
        tts_repository=tts_repository,
    )


@admin_router.callback_query(F.data.startswith("adm:persona:cleartts:"), SuperAdminFilter())
async def cb_persona_clear_tts(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    await _clear_state_safe(state)
    preset_id = _parse_cb_int(callback.data, 3)
    if preset_id is None:
        await callback.answer("参数解析失败", show_alert=True)
        return
    await _update_persona_voice_and_refresh(
        callback, session_factory, persona_repo, preset_id, None, "已取消人设默认音色绑定"
    )
