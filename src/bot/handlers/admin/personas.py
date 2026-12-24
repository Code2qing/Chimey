"""超管私聊控制台：🎭 全局预设人设 CRUD 回调处理器。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.exc import IntegrityError

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPersonaPresetState
from src.db.repositories import PersonaPresetRepository
from src.db.repositories import persona_repo as default_persona_repo
from src.db.repositories.tts import TTSRepository
from src.db.repositories.tts import tts_repo as default_tts_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.persona import PERSONA_PROMPT_MAX_LEN
from src.services.templates import load_persona_templates

from .persona_inputs import (  # noqa: F401  re-export & ensure FSM handlers registered
    EDIT_FIELD_PROMPTS,
    get_edit_field_prompt,
    handle_create_persona_desc,
    handle_create_persona_name,
    handle_create_persona_prompt,
    handle_edit_persona_field,
    load_preset_detail,
)
from .persona_keyboards import (
    _build_preset_detail_keyboard,
    _build_presets_list_keyboard,
    _render_preset_delete_confirm_text,
    _render_preset_detail_text,
    _render_presets_list_text,
)
from .utils import _build_confirm_keyboard, _edit_panel, _parse_cb_int


async def _refresh_presets_list(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    repo: PersonaPresetRepository,
    page: int = 0,
    prefix: str = "",
    *,
    locale: str | None = None,
) -> None:
    eff_locale = locale or resolve_admin_locale(callback)
    async with session_factory() as session:
        items = await repo.list_presets_with_counts(session)
    text = _render_presets_list_text(items, locale=eff_locale)
    if prefix:
        text = f"{prefix}\n\n{text}"
    await _edit_panel(
        callback,
        text,
        _build_presets_list_keyboard(items, page=page, locale=eff_locale),
        is_html=True,
    )


@admin_router.callback_query(
    (F.data == "adm:personas") | F.data.startswith("adm:personas:"),
    SuperAdminFilter(),
)
async def cb_personas_list(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """查看全局预设人设列表（带分页与绑定群数）。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    page = max(0, _parse_cb_int(callback.data, 2) or 0)
    await _refresh_presets_list(
        callback, session_factory, persona_repo, page=page, locale=locale
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:persona:view:"), SuperAdminFilter())
async def cb_persona_detail(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """查看单个预设人设详情。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    preset_id = _parse_cb_int(callback.data, 3)
    if preset_id is None:
        await callback.answer(t("adm.err.invalid_param", locale), show_alert=True)
        return
    preset, bound_count = await load_preset_detail(session_factory, persona_repo, preset_id)
    if preset is None:
        await callback.answer(t("adm.persona.err.not_found", locale), show_alert=True)
        await _refresh_presets_list(callback, session_factory, persona_repo, locale=locale)
        return
    await _edit_panel(
        callback,
        _render_preset_detail_text(preset, bound_count, locale=locale),
        _build_preset_detail_keyboard(preset.id, locale=locale),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data == "adm:persona:import_tpl", SuperAdminFilter())
async def cb_persona_import_templates(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository = default_persona_repo,
    tts_repository: TTSRepository = default_tts_repo,
) -> None:
    """从本地 templates/personas.json 幂等一键导入示例预设人设（同名跳过，匹配同名音色自动绑定）。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    templates = load_persona_templates(locale=locale)
    if not templates:
        await callback.answer(t("adm.persona.err.tpl_missing", locale), show_alert=True)
        return

    imported = 0
    skipped = 0
    voice_bound = 0
    async with session_factory.begin() as session:
        existing_rows = await persona_repo.list_presets(session)
        existing_names = {p.name for p in existing_rows}
        voices = await tts_repository.list_voices(session)
        voice_by_name = {v.display_name: v.id for v in voices}
        for tpl in templates:
            if tpl.name in existing_names:
                skipped += 1
                continue
            try:
                async with session.begin_nested():
                    preset = await persona_repo.create_preset(
                        session,
                        name=tpl.name,
                        prompt=tpl.prompt,
                        description=tpl.description,
                    )
            except IntegrityError:
                skipped += 1
                existing_names.add(tpl.name)
                continue
            imported += 1
            existing_names.add(tpl.name)
            if tpl.recommended_voice_name and tpl.recommended_voice_name in voice_by_name:
                await persona_repo.update_preset(
                    session, preset.id, tts_voice_id=voice_by_name[tpl.recommended_voice_name]
                )
                voice_bound += 1

    voice_tip = t("adm.persona.import.voice_tip", locale, count=voice_bound) if voice_bound else ""
    prefix = t(
        "adm.persona.import.done",
        locale,
        imported=imported,
        skipped=skipped,
        voice_tip=voice_tip,
    )
    await _refresh_presets_list(
        callback, session_factory, persona_repo, page=0, prefix=prefix, locale=locale
    )
    await callback.answer(
        t("adm.persona.import.toast", locale, imported=imported, skipped=skipped)
    )


@admin_router.callback_query(F.data == "adm:persona:add", SuperAdminFilter())
async def cb_persona_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    """启动新增预设人设流程（步骤 1/3：名称）。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    await state.set_state(AdminPersonaPresetState.waiting_create_name)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("common.btn.cancel_back", locale), callback_data="adm:personas:0")]
        ]
    )
    await _edit_panel(callback, t("adm.persona.add.step1", locale), kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data == "adm:persona:skip_desc", SuperAdminFilter())
async def cb_persona_skip_desc(callback: CallbackQuery, state: FSMContext) -> None:
    """新增预设步骤 2/3 点击跳过简介，进入步骤 3/3 提示词输入。"""
    locale = resolve_admin_locale(callback)
    if await state.get_state() != AdminPersonaPresetState.waiting_create_desc:
        await callback.answer(t("adm.persona.add.not_in_desc", locale), show_alert=True)
        return
    data = await state.get_data()
    safe_name = html.escape(str(data.get("create_name", "")))
    await state.update_data(create_desc=None)
    await state.set_state(AdminPersonaPresetState.waiting_create_prompt)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("common.btn.cancel_back", locale), callback_data="adm:personas:0")]
        ]
    )
    await _edit_panel(
        callback,
        t(
            "adm.persona.add.step3",
            locale,
            name=safe_name,
            desc=t("adm.persona.desc_unset", locale),
            max_len=PERSONA_PROMPT_MAX_LEN,
        ),
        kb,
        is_html=True,
    )
    await callback.answer(t("adm.persona.add.skipped_toast", locale))


@admin_router.callback_query(F.data.startswith("adm:persona:edit:"), SuperAdminFilter())
async def cb_persona_edit_start(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """进入修改预设名称 / 简介 / 提示词的输入状态。"""
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":")
    preset_id = _parse_cb_int(callback.data, 3)
    field = parts[4] if len(parts) > 4 else ""
    if preset_id is None or field not in EDIT_FIELD_PROMPTS:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    preset, _ = await load_preset_detail(session_factory, persona_repo, preset_id)
    if preset is None:
        await callback.answer(t("adm.persona.err.not_found", locale), show_alert=True)
        return
    title, hint = get_edit_field_prompt(field, locale)
    await state.clear()
    await state.set_state(AdminPersonaPresetState.waiting_edit_field)
    await state.update_data(preset_id=preset_id, edit_field=field)
    rows: list[list[InlineKeyboardButton]] = []
    if field == "description" and preset.description:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("adm.persona.btn.clear_desc", locale),
                    callback_data=f"adm:persona:clear_desc:{preset_id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=t("adm.persona.btn.back_detail", locale),
                callback_data=f"adm:persona:view:{preset_id}",
            )
        ]
    )
    safe_name = html.escape(preset.name or "")
    await _edit_panel(
        callback,
        t(
            "adm.persona.edit.prompt_body",
            locale,
            title=html.escape(title),
            name=safe_name,
            hint=html.escape(hint),
        ),
        InlineKeyboardMarkup(inline_keyboard=rows),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:persona:clear_desc:"), SuperAdminFilter())
async def cb_persona_clear_desc(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """一键清空预设简介并回到详情页。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    preset_id = _parse_cb_int(callback.data, 3)
    if preset_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        updated = await persona_repo.update_preset(session, preset_id, description=None)
    if updated is None:
        await callback.answer(t("adm.persona.err.not_found", locale), show_alert=True)
        return
    preset, bound_count = await load_preset_detail(session_factory, persona_repo, preset_id)
    if preset is not None:
        await _edit_panel(
            callback,
            _render_preset_detail_text(preset, bound_count, locale=locale),
            _build_preset_detail_keyboard(preset.id, locale=locale),
            is_html=True,
        )
    await callback.answer(t("adm.persona.toast.desc_cleared", locale))


@admin_router.callback_query(F.data.startswith("adm:persona:del:"), SuperAdminFilter())
async def cb_persona_delete_confirm(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """弹出删除预设人设的二次确认面板（展示受影响群数）。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    preset_id = _parse_cb_int(callback.data, 3)
    if preset_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    preset, bound_count = await load_preset_detail(session_factory, persona_repo, preset_id)
    if preset is None:
        await callback.answer(t("adm.persona.err.not_found", locale), show_alert=True)
        return
    await _edit_panel(
        callback,
        _render_preset_delete_confirm_text(preset, bound_count, locale=locale),
        _build_confirm_keyboard(
            t("adm.persona.btn.confirm_del", locale),
            f"adm:persona:delok:{preset_id}",
            f"adm:persona:view:{preset_id}",
            locale=locale,
        ),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:persona:delok:"), SuperAdminFilter())
async def cb_persona_delete_execute(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    persona_repo: PersonaPresetRepository = default_persona_repo,
) -> None:
    """执行删除预设人设，关联群组由外键 ON DELETE SET NULL 自动恢复默认。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    preset_id = _parse_cb_int(callback.data, 3)
    if preset_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        deleted = await persona_repo.delete_preset(session, preset_id)
    await callback.answer(
        t("adm.persona.toast.deleted", locale) if deleted else t("adm.persona.toast.already_deleted", locale)
    )
    await _refresh_presets_list(callback, session_factory, persona_repo, page=0, locale=locale)
