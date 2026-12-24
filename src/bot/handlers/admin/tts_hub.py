"""超管私聊控制台：🔊 全局 TTS 总览、全局配置与 TTS 供应商 CRUD 回调处理器。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminTTSInputState
from src.db.repositories.tts import GLOBAL_TTS_CHAT_ID, TTSRepository
from src.db.repositories.tts import tts_repo as default_tts_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.templates import (
    get_tts_provider_template,
    load_tts_provider_templates,
    match_tts_provider_template_by_base,
)

from .tts_keyboards import (
    _build_tts_provider_keyboard,
    _build_tts_voice_picker_keyboard,
    _build_ttshub_keyboard,
    _render_tts_provider_text,
    _render_ttshub_text,
)
from .tts_voices import (  # noqa: F401  向后兼容重导出
    cb_tts_voice_add_start,
    cb_tts_voice_cycle_format,
    cb_tts_voice_del_confirm,
    cb_tts_voice_del_exec,
    cb_tts_voice_detail,
    cb_tts_voice_edit_start,
    cb_tts_voice_preview,
    cb_tts_voice_toggle_syntax,
    clear_tts_state_safe,
    send_tts_voice_preview,
)
from .utils import _build_confirm_keyboard, _edit_panel, _parse_cb_entity_id, _parse_cb_int

_PROVIDER_EDIT_FIELDS = ("name", "base", "key", "headers")


async def _load_ttshub_panel(
    session_factory: SessionFactory,
    repo: TTSRepository,
    *,
    tts_timeout: float | None = None,
    locale: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """短只读事务读取全局 TTS 配置与供应商列表并构建面板文本与键盘。"""
    async with session_factory() as session:
        global_cfg = await repo.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        providers = await repo.list_providers(session)
        text = _render_ttshub_text(global_cfg, providers, tts_timeout=tts_timeout, locale=locale)
        kb = _build_ttshub_keyboard(global_cfg, providers, tts_timeout=tts_timeout, locale=locale)
    return text, kb


async def _refresh_ttshub(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    repo: TTSRepository,
    prefix: str = "",
    *,
    tts_timeout: float | None = None,
    locale: str | None = None,
) -> None:
    eff_locale = locale or resolve_admin_locale(callback)
    text, kb = await _load_ttshub_panel(
        session_factory, repo, tts_timeout=tts_timeout, locale=eff_locale
    )
    if prefix:
        text = f"{prefix}\n\n{text}"
    await _edit_panel(callback, text, kb, is_html=True)


@admin_router.callback_query(F.data == "adm:ttshub", SuperAdminFilter())
async def cb_tts_hub(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    await _refresh_ttshub(callback, session_factory, tts_repository, locale=locale)
    await callback.answer()


@admin_router.callback_query(F.data == "adm:ttstoggle_global", SuperAdminFilter())
async def cb_tts_toggle_global(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    async with session_factory.begin() as session:
        cfg = await tts_repository.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        new_state = not bool(cfg and cfg.enabled)
        await tts_repository.upsert_chat_config(session, GLOBAL_TTS_CHAT_ID, enabled=new_state)
    await _refresh_ttshub(callback, session_factory, tts_repository, locale=locale)
    await callback.answer(
        t("admin_tts.toast.global_on" if new_state else "admin_tts.toast.global_off", locale)
    )


@admin_router.callback_query(
    (F.data == "adm:ttsglobal_voice") | F.data.startswith("adm:ttsglobal_voice:"),
    SuperAdminFilter(),
)
async def cb_tts_global_voice_picker(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    page = max(0, _parse_cb_int(callback.data, 2) or 0)
    async with session_factory() as session:
        global_cfg = await tts_repository.get_chat_config(session, GLOBAL_TTS_CHAT_ID)
        voices = await tts_repository.list_voices(session)
    cur_vid = global_cfg.voice_id if global_cfg else None
    kb = _build_tts_voice_picker_keyboard(
        voices,
        select_prefix="adm:ttsglobal_setv",
        current_voice_id=cur_vid,
        clear_callback="adm:ttsglobal_clearv",
        back_callback="adm:ttshub",
        clear_label=t("admin_tts.picker.clear_global", locale),
        page=page,
        page_prefix="adm:ttsglobal_voice",
        locale=locale,
    )
    await _edit_panel(callback, t("admin_tts.picker.global_title", locale), kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsglobal_setv:"), SuperAdminFilter())
async def cb_tts_global_set_voice(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    vid = _parse_cb_entity_id(callback.data)
    if vid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    found = False
    async with session_factory.begin() as session:
        if await tts_repository.get_voice(session, vid) is not None:
            await tts_repository.upsert_chat_config(session, GLOBAL_TTS_CHAT_ID, voice_id=vid)
            found = True
    if not found:
        await callback.answer(t("admin_tts.err.voice_missing", locale), show_alert=True)
        return
    await _refresh_ttshub(
        callback,
        session_factory,
        tts_repository,
        prefix=t("admin_tts.prefix.global_voice_updated", locale),
        locale=locale,
    )
    await callback.answer(t("admin_tts.toast.global_voice_set", locale))


@admin_router.callback_query(F.data == "adm:ttsglobal_clearv", SuperAdminFilter())
async def cb_tts_global_clear_voice(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    async with session_factory.begin() as session:
        await tts_repository.upsert_chat_config(session, GLOBAL_TTS_CHAT_ID, voice_id=None)
    await _refresh_ttshub(callback, session_factory, tts_repository, locale=locale)
    await callback.answer(t("admin_tts.toast.global_voice_cleared", locale))


@admin_router.callback_query(F.data.startswith("adm:ttsglobal_cfg:"), SuperAdminFilter())
async def cb_tts_global_cfg_start(callback: CallbackQuery, state: FSMContext) -> None:
    locale = resolve_admin_locale(callback)
    field = (callback.data or "").split(":", 2)[-1]
    if field not in ("auto", "explicit"):
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action=f"global_cfg_{field}")
    hint = t(
        "admin_tts.cfg.global_auto_hint" if field == "auto" else "admin_tts.cfg.global_explicit_hint",
        locale,
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("admin_tts.btn.cancel_back", locale), callback_data="adm:ttshub")]
        ]
    )
    await _edit_panel(
        callback, t("admin_tts.cfg.global_title", locale, hint=hint), kb, is_html=True
    )
    await callback.answer()


@admin_router.callback_query(F.data == "adm:ttsprovadd", SuperAdminFilter())
async def cb_tts_provider_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    """新增 TTS 供应商：先展示本地 templates/tts_presets.json 厂商预设与自定义入口。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    presets = load_tts_provider_templates(locale=locale)
    rows = [
        [InlineKeyboardButton(text=f"🏢 {tpl.name}", callback_data=f"adm:ttsprovadd_tpl:{tpl.id}")]
        for tpl in presets
    ]
    rows.append(
        [
            InlineKeyboardButton(
                text=t("admin_tts.add_prov.btn_custom", locale), callback_data="adm:ttsprovadd_custom"
            )
        ]
    )
    rows.append(
        [InlineKeyboardButton(text=t("admin_tts.picker.btn_back", locale), callback_data="adm:ttshub")]
    )
    await _edit_panel(
        callback,
        t("admin_tts.add_prov.prompt", locale),
        InlineKeyboardMarkup(inline_keyboard=rows),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsprovadd_tpl:"), SuperAdminFilter())
async def cb_tts_provider_add_from_preset(callback: CallbackQuery, state: FSMContext) -> None:
    locale = resolve_admin_locale(callback)
    tpl_id = (callback.data or "").split(":", 2)[-1]
    tpl = get_tts_provider_template(tpl_id, locale=locale)
    if tpl is None:
        await callback.answer(t("admin_tts.err.tpl_missing", locale), show_alert=True)
        return
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(
        tts_action="add_provider_preset",
        preset_name=tpl.name,
        preset_protocol=tpl.protocol,
        preset_api_base=tpl.api_base,
        preset_extra_headers=tpl.extra_headers,
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("admin_tts.picker.btn_back", locale), callback_data="adm:ttsprovadd")]
        ]
    )
    hint_line = f"\n💡 {html.escape(tpl.hint)}" if tpl.hint else ""
    await _edit_panel(
        callback,
        t(
            "admin_tts.add_prov.preset_prompt",
            locale,
            name=html.escape(tpl.name),
            api_base=html.escape(tpl.api_base),
            hint_line=hint_line,
        ),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data == "adm:ttsprovadd_custom", SuperAdminFilter())
async def cb_tts_provider_add_custom(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action="add_provider")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("admin_tts.picker.btn_back", locale), callback_data="adm:ttsprovadd")]
        ]
    )
    await _edit_panel(callback, t("admin_tts.add_prov.custom_prompt", locale), kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(
    F.data.startswith("adm:ttsvoice_import:") | F.data.startswith("adm:ttsvoice_import_tpl:"),
    SuperAdminFilter(),
)
async def cb_tts_import_template_voices(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    """从本地 templates/tts_presets.json 幂等一键导入示例音色至当前 TTS 供应商。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    raw_cb = callback.data or ""
    parts = raw_cb.split(":")
    pid = _parse_cb_entity_id(raw_cb)
    if pid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    async with session_factory() as session:
        provider = await tts_repository.get_provider(session, pid)
    if provider is None:
        await callback.answer(t("admin_tts.err.prov_missing", locale), show_alert=True)
        return

    tpl = (
        get_tts_provider_template(parts[3], locale=locale)
        if raw_cb.startswith("adm:ttsvoice_import_tpl:") and len(parts) >= 4
        else match_tts_provider_template_by_base(provider.api_base, locale=locale)
    )
    if tpl is None:
        presets = load_tts_provider_templates(locale=locale)
        rows = [
            [
                InlineKeyboardButton(
                    text=t("admin_tts.import.btn_pack", locale, name=p.name, count=len(p.voices)),
                    callback_data=f"adm:ttsvoice_import_tpl:{pid}:{p.id}",
                )
            ]
            for p in presets
            if p.voices
        ]
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("admin_tts.voice.btn_back_prov", locale), callback_data=f"adm:ttsprov:{pid}"
                )
            ]
        )
        await _edit_panel(
            callback,
            t("admin_tts.import.choose_pack", locale, name=html.escape(provider.name)),
            InlineKeyboardMarkup(inline_keyboard=rows),
            is_html=True,
        )
        await callback.answer()
        return

    imported = 0
    skipped = 0
    async with session_factory.begin() as session:
        fresh_prov = await tts_repository.get_provider(session, pid)
        existing_names = {v.display_name for v in (fresh_prov.voices if fresh_prov else [])}
        for v_tpl in tpl.voices:
            if v_tpl.display_name in existing_names:
                skipped += 1
                continue
            await tts_repository.create_voice(
                session,
                provider_id=pid,
                display_name=v_tpl.display_name,
                model_key=v_tpl.model_key,
                voice_id=v_tpl.voice_id,
                emotion_syntax=v_tpl.emotion_syntax,
                speed=v_tpl.speed,
                response_format=v_tpl.response_format,
                price_per_m_bytes=v_tpl.price_per_m_bytes,
            )
            imported += 1
            existing_names.add(v_tpl.display_name)

    async with session_factory() as session:
        updated_prov = await tts_repository.get_provider(session, pid)
    if updated_prov is not None:
        prefix = t(
            "admin_tts.import.done_prefix",
            locale,
            name=html.escape(tpl.name),
            imported=imported,
            skipped=skipped,
        )
        await _edit_panel(
            callback,
            f"{prefix}\n\n{_render_tts_provider_text(updated_prov, locale=locale)}",
            _build_tts_provider_keyboard(updated_prov, locale=locale),
            is_html=True,
        )
    await callback.answer(
        t("admin_tts.import.done_toast", locale, imported=imported, skipped=skipped)
    )


@admin_router.callback_query(F.data.startswith("adm:ttsprov:"), SuperAdminFilter())
async def cb_tts_provider_detail(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await state.clear()
    locale = resolve_admin_locale(callback)
    pid = _parse_cb_entity_id(callback.data)
    if pid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    async with session_factory() as session:
        provider = await tts_repository.get_provider(session, pid)
        panel = (
            (
                _render_tts_provider_text(provider, locale=locale),
                _build_tts_provider_keyboard(provider, locale=locale),
            )
            if provider
            else None
        )
    if not panel:
        await callback.answer(t("admin_tts.err.prov_missing", locale), show_alert=True)
        return
    await _edit_panel(callback, *panel, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsprovedit:"), SuperAdminFilter())
async def cb_tts_provider_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":", 3)
    pid = _parse_cb_entity_id(callback.data)
    if pid is None or len(parts) < 4 or parts[3] not in _PROVIDER_EDIT_FIELDS:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    field = parts[3]
    label = t(f"admin_tts.prov_edit.{field}.label", locale)
    hint = t(f"admin_tts.prov_edit.{field}.hint", locale)
    await state.clear()
    await state.set_state(AdminTTSInputState.waiting_input)
    await state.update_data(tts_action=f"edit_provider_{field}", entity_id=pid)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("admin_tts.picker.btn_back", locale), callback_data=f"adm:ttsprov:{pid}")]
        ]
    )
    await _edit_panel(
        callback,
        t("admin_tts.edit.prompt", locale, label=html.escape(label), hint=hint),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsprovdel:"), SuperAdminFilter())
async def cb_tts_provider_del_confirm(
    callback: CallbackQuery, state: FSMContext | None = None
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    pid = _parse_cb_entity_id(callback.data)
    if pid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    kb = _build_confirm_keyboard(
        t("admin_tts.btn.confirm_del", locale),
        f"adm:ttsprovdelok:{pid}",
        f"adm:ttsprov:{pid}",
        locale=locale,
    )
    await _edit_panel(callback, t("admin_tts.del_prov.confirm", locale), kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ttsprovdelok:"), SuperAdminFilter())
async def cb_tts_provider_del_exec(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    state: FSMContext | None = None,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    await clear_tts_state_safe(state)
    locale = resolve_admin_locale(callback)
    pid = _parse_cb_entity_id(callback.data)
    if pid is None:
        await callback.answer(t("admin_tts.err.param", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        await tts_repository.delete_provider(session, pid)
    await _refresh_ttshub(
        callback,
        session_factory,
        tts_repository,
        prefix=t("admin_tts.del_prov.done_prefix", locale),
        locale=locale,
    )
    await callback.answer(t("admin_tts.toast.deleted", locale))
