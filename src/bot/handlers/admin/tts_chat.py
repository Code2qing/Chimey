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
from src.i18n import resolve_admin_locale, t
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
    *,
    locale: str | None = None,
) -> bool:
    eff_locale = locale or resolve_admin_locale(callback)
    async with session_factory() as session:
        chat = await c_repo.get_chat(session, chat_id)
        if not chat:
            text, kb = None, None
        else:
            global_cfg, chat_cfg = await t_repo.get_effective_configs(session, chat_id)
            text = _render_chat_tts_text(chat, global_cfg, chat_cfg, locale=eff_locale)
            kb = _build_chat_tts_keyboard(chat, global_cfg, chat_cfg, locale=eff_locale)
    if text is None or kb is None:
        await callback.answer(
            t("admin_tts.err.chat_missing", eff_locale, chat_id=chat_id), show_alert=True
        )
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
    locale = resolve_admin_locale(callback)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None:
        await callback.answer(t("admin_tts.err.param_parse", locale), show_alert=True)
        return
    if await _refresh_chat_tts_panel(
        callback, session_factory, cid, chat_repo, tts_repository, locale=locale
    ):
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
    locale = resolve_admin_locale(callback)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None:
        await callback.answer(t("admin_tts.err.param_parse", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        cfg = await tts_repository.get_chat_config(session, cid)
        new_state = not bool(cfg and cfg.enabled)
        await tts_repository.upsert_chat_config(session, cid, enabled=new_state)
    await _refresh_chat_tts_panel(
        callback, session_factory, cid, chat_repo, tts_repository, locale=locale
    )
    await callback.answer(
        t("admin_tts.chat.toast_on" if new_state else "admin_tts.chat.toast_off", locale)
    )


@admin_router.callback_query(F.data.startswith("adm:ttschat_voice:"), SuperAdminFilter())
async def cb_chat_tts_voice_picker(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await _clear_state_safe(state)
    locale = resolve_admin_locale(callback)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None:
        await callback.answer(t("admin_tts.err.param_parse", locale), show_alert=True)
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
        locale=locale,
    )
    await _edit_panel(callback, t("admin_tts.chat.picker_title", locale), kb, is_html=True)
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
    locale = resolve_admin_locale(callback)
    cid = _parse_cb_int(callback.data, 2)
    vid = _parse_cb_int(callback.data, 3)
    if cid is None or vid is None:
        await callback.answer(t("admin_tts.err.param_parse", locale), show_alert=True)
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
        await callback.answer(t("admin_tts.err.voice_deleted", locale), show_alert=True)
        return
    await _refresh_chat_tts_panel(
        callback, session_factory, cid, chat_repo, tts_repository, locale=locale
    )
    await callback.answer(t("admin_tts.chat.toast_voice_set", locale))


@admin_router.callback_query(F.data.startswith("adm:ttschat_clearv:"), SuperAdminFilter())
async def cb_chat_tts_clear_voice(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    chat_repo: ChatRepository = default_chat_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await _clear_state_safe(state)
    locale = resolve_admin_locale(callback)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None:
        await callback.answer(t("admin_tts.err.param_parse", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        await tts_repository.upsert_chat_config(session, cid, voice_id=None)
    await _refresh_chat_tts_panel(
        callback, session_factory, cid, chat_repo, tts_repository, locale=locale
    )
    await callback.answer(t("admin_tts.chat.toast_voice_cleared", locale))


@admin_router.callback_query(F.data.startswith("adm:ttschat_cfg:"), SuperAdminFilter())
async def cb_chat_tts_cfg_start(callback: CallbackQuery, state: FSMContext) -> None:
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":", 3)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None or len(parts) < 4 or parts[3] not in ("auto", "explicit"):
        await callback.answer(t("admin_tts.err.param_parse", locale), show_alert=True)
        return
    field = parts[3]
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action=f"chat_cfg_{field}", chat_id=cid)
    hint = t(
        "admin_tts.chat.cfg_auto_hint" if field == "auto" else "admin_tts.chat.cfg_explicit_hint",
        locale,
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("admin_tts.btn.cancel_back", locale), callback_data=f"adm:ttsmenu:{cid}"
                )
            ]
        ]
    )
    await _edit_panel(
        callback, t("admin_tts.chat.cfg_title", locale, hint=hint), kb, is_html=True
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
    locale = resolve_admin_locale(callback)
    cid = _parse_cb_chat_id(callback.data)
    if cid is None or callback.message is None:
        await callback.answer(t("admin_tts.err.param_parse", locale), show_alert=True)
        return
    async with session_factory() as session:
        chat = await chat_repo.get_chat(session, cid)
        global_cfg, chat_cfg = await tts_repository.get_effective_configs(session, cid)
    voice, _ = describe_effective_voice(chat_cfg, chat, global_cfg)
    if voice is None:
        await callback.answer(t("admin_tts.preview.group_no_voice", locale), show_alert=True)
        return
    await callback.answer(t("admin_tts.preview.group_synthesizing", locale))
    await send_tts_voice_preview(
        callback,
        voice,
        title_prefix=t("admin_tts.preview.group_title", locale),
        locale=locale,
    )


@admin_router.callback_query(F.data.startswith("adm:persona:tts:"), SuperAdminFilter())
async def cb_persona_tts_picker(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    persona_repo: PersonaPresetRepository = default_persona_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await _clear_state_safe(state)
    locale = resolve_admin_locale(callback)
    preset_id = _parse_cb_int(callback.data, 3)
    if preset_id is None:
        await callback.answer(t("admin_tts.err.param_parse", locale), show_alert=True)
        return
    page = max(0, _parse_cb_int(callback.data, 4) or 0)
    async with session_factory() as session:
        preset = await persona_repo.get_preset(session, preset_id)
        voices = await tts_repository.list_voices(session)
    if preset is None:
        await callback.answer(t("admin_tts.err.preset_missing", locale), show_alert=True)
        return
    kb = _build_tts_voice_picker_keyboard(
        voices,
        select_prefix=f"adm:persona:settts:{preset_id}",
        current_voice_id=getattr(preset, "tts_voice_id", None),
        clear_callback=f"adm:persona:cleartts:{preset_id}",
        back_callback=f"adm:persona:view:{preset_id}",
        clear_label=t("admin_tts.picker.clear_persona", locale),
        page=page,
        page_prefix=f"adm:persona:tts:{preset_id}",
        locale=locale,
    )
    await _edit_panel(
        callback,
        t("admin_tts.persona.picker_title", locale, name=html.escape(preset.name)),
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
    *,
    locale: str | None = None,
) -> None:
    eff_locale = locale or resolve_admin_locale(callback)
    try:
        async with session_factory.begin() as session:
            if voice_id is not None and tts_repository is not None:
                if await tts_repository.get_voice(session, voice_id) is None:
                    updated = "missing_voice"
                else:
                    updated = await persona_repo.update_preset(
                        session, preset_id, tts_voice_id=voice_id
                    )
            else:
                updated = await persona_repo.update_preset(
                    session, preset_id, tts_voice_id=voice_id
                )
    except IntegrityError:
        await callback.answer(t("admin_tts.err.voice_deleted_retry", eff_locale), show_alert=True)
        return
    if updated == "missing_voice":
        await callback.answer(t("admin_tts.err.voice_deleted", eff_locale), show_alert=True)
        return
    if updated is None:
        await callback.answer(t("admin_tts.err.preset_missing", eff_locale), show_alert=True)
        return
    preset, bound_count = await load_preset_detail(session_factory, persona_repo, preset_id)
    if preset is not None:
        await _edit_panel(
            callback,
            _render_preset_detail_text(preset, bound_count, locale=eff_locale),
            _build_preset_detail_keyboard(preset.id, locale=eff_locale),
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
    locale = resolve_admin_locale(callback)
    preset_id = _parse_cb_int(callback.data, 3)
    vid = _parse_cb_int(callback.data, 4)
    if preset_id is None or vid is None:
        await callback.answer(t("admin_tts.err.param_parse", locale), show_alert=True)
        return
    await _update_persona_voice_and_refresh(
        callback,
        session_factory,
        persona_repo,
        preset_id,
        vid,
        t("admin_tts.persona.toast_bound", locale),
        tts_repository=tts_repository,
        locale=locale,
    )


@admin_router.callback_query(F.data.startswith("adm:persona:cleartts:"), SuperAdminFilter())
async def cb_persona_clear_tts(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    await _clear_state_safe(state)
    locale = resolve_admin_locale(callback)
    preset_id = _parse_cb_int(callback.data, 3)
    if preset_id is None:
        await callback.answer(t("admin_tts.err.param_parse", locale), show_alert=True)
        return
    await _update_persona_voice_and_refresh(
        callback,
        session_factory,
        persona_repo,
        preset_id,
        None,
        t("admin_tts.persona.toast_cleared", locale),
        locale=locale,
    )
