"""超管私聊控制台：🌐 模型供应商与模型注册表（能力标签、三档积分定价、连通性测试）回调处理器。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPanelInputState
from src.db.repositories.llm import LLMRepository
from src.db.repositories.llm import llm_repo as default_llm_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.billing import GLOBAL_CONFIG_CHAT_ID
from src.services.llm import DEFAULT_LLM_PROTOCOL
from src.services.llm_config import (
    LLMConfigError,
    LLMConfigValidationError,
    decrypt_api_key,
    test_llm_triple,
)

from .consts import LLM_HUB_INPUT_FIELDS, get_llm_hub_input_field
from .llm_keyboards import (
    _build_llmhub_keyboard,
    _build_model_keyboard,
    _build_provider_keyboard,
    _render_llmhub_text,
    _render_model_text,
    _render_provider_text,
)
from .provider_inputs import handle_llm_hub_input
from .utils import _build_confirm_keyboard, _edit_panel, _parse_cb_entity_id

__all__ = ["_load_llmhub_panel", "_refresh_llmhub_panel", "handle_llm_hub_input"]


async def _load_llmhub_panel(
    session_factory: SessionFactory,
    repo: LLMRepository,
    *,
    llm_timeout: float | None = None,
    locale: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """短只读事务读取全局 LLM 角色绑定与供应商列表并构建面板文本与键盘。"""
    async with session_factory() as session:
        global_cfg = await repo.get_binding(session, GLOBAL_CONFIG_CHAT_ID)
        providers = await repo.list_providers(session)
        text = _render_llmhub_text(global_cfg, providers, llm_timeout=llm_timeout, locale=locale)
        kb = _build_llmhub_keyboard(global_cfg, providers, llm_timeout=llm_timeout, locale=locale)
    return text, kb


async def _refresh_llmhub_panel(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    repo: LLMRepository,
    prefix: str = "",
    *,
    llm_timeout: float | None = None,
    locale: str | None = None,
) -> None:
    eff_locale = locale or resolve_admin_locale(callback)
    text, kb = await _load_llmhub_panel(
        session_factory, repo, llm_timeout=llm_timeout, locale=eff_locale
    )
    if prefix:
        text = f"{prefix}\n\n{text}"
    await _edit_panel(callback, text, kb, is_html=True)


@admin_router.callback_query(F.data == "adm:llmhub", SuperAdminFilter())
async def cb_llm_hub(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """进入「🌐 模型与供应商管理」总览面板"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    await _refresh_llmhub_panel(callback, session_factory, llm_repository, locale=locale)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:prov:"), SuperAdminFilter())
async def cb_provider_detail(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """查看单个供应商详情及旗下模型列表"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    provider_id = _parse_cb_entity_id(callback.data)
    if provider_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    async with session_factory() as session:
        provider = await llm_repository.get_provider(session, provider_id)
        panel = (
            (_render_provider_text(provider, locale=locale), _build_provider_keyboard(provider, locale=locale))
            if provider
            else None
        )
    if not panel:
        await callback.answer(t("adm.llm.err.prov_missing", locale), show_alert=True)
        return
    await _edit_panel(callback, *panel, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:provedit:"), SuperAdminFilter())
async def cb_provider_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    """进入修改供应商名称 / API Base / API Key 的输入状态"""
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":", 3)
    provider_id = _parse_cb_entity_id(callback.data)
    if provider_id is None or len(parts) < 4 or parts[3] not in LLM_HUB_INPUT_FIELDS:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    key = parts[3]
    label, hint = get_llm_hub_input_field(key, locale)
    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(config_scope="llm_hub", config_key=key, provider_id=provider_id)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("adm.llm.btn.back_prov", locale), callback_data=f"adm:prov:{provider_id}")]
        ]
    )
    await _edit_panel(
        callback,
        t("adm.llm.input.prov_prompt", locale, label=html.escape(label), hint=hint),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:provdel:"), SuperAdminFilter())
async def cb_provider_delete_confirm(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """弹出删除供应商二次确认提示"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    provider_id = _parse_cb_entity_id(callback.data)
    if provider_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    async with session_factory() as session:
        provider = await llm_repository.get_provider(session, provider_id)
        meta = (provider.name, len(provider.models or [])) if provider else None
    if not meta:
        await callback.answer(t("adm.llm.err.prov_missing", locale), show_alert=True)
        return
    prov_name, m_count = meta
    kb = _build_confirm_keyboard(
        t("adm.llm.del_prov.confirm_btn", locale),
        f"adm:provdelok:{provider_id}",
        f"adm:prov:{provider_id}",
        locale=locale,
    )
    await _edit_panel(
        callback,
        t("adm.llm.del_prov.confirm_body", locale, name=html.escape(prov_name), count=m_count),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:provdelok:"), SuperAdminFilter())
async def cb_provider_delete(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """确认删除供应商（级联清理旗下模型并自动解绑槽位）"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    provider_id = _parse_cb_entity_id(callback.data)
    if provider_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        deleted = await llm_repository.delete_provider(session, provider_id)
    msg = t("adm.llm.del_prov.done", locale) if deleted else t("adm.llm.del_prov.missing", locale)
    await _refresh_llmhub_panel(callback, session_factory, llm_repository, prefix=msg, locale=locale)
    await callback.answer(msg)


@admin_router.callback_query(F.data.startswith("adm:mdladd:"), SuperAdminFilter())
async def cb_model_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    """进入在某供应商下新增模型的输入状态（支持切换创建后自动连通性测试）"""
    locale = resolve_admin_locale(callback)
    provider_id = _parse_cb_entity_id(callback.data)
    if provider_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    parts = (callback.data or "").split(":")
    auto_test = len(parts) >= 4 and parts[3] == "autotest"
    label, hint = get_llm_hub_input_field("add_model", locale)
    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(
        config_scope="llm_hub",
        config_key="add_model",
        provider_id=provider_id,
        auto_test_model=auto_test,
    )
    next_flag = "notest" if auto_test else "autotest"
    state_label = t("gcfg.val.bool_on", locale) if auto_test else t("gcfg.val.bool_off", locale)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("adm.llm.btn.auto_test_toggle", locale, state=state_label),
                    callback_data=f"adm:mdladd:{provider_id}:{next_flag}",
                )
            ],
            [InlineKeyboardButton(text=t("adm.llm.btn.back_prov", locale), callback_data=f"adm:prov:{provider_id}")],
        ]
    )
    await _edit_panel(
        callback,
        t("adm.llm.input.model_prompt", locale, label=html.escape(label), hint=hint),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:mdl:"), SuperAdminFilter())
async def cb_model_detail(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """查看单个模型详情、能力开关与积分定价"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    model_id = _parse_cb_entity_id(callback.data)
    if model_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    async with session_factory() as session:
        model = await llm_repository.get_model(session, model_id)
        panel = (
            (_render_model_text(model, locale=locale), _build_model_keyboard(model, locale=locale))
            if model
            else None
        )
    if not panel:
        await callback.answer(t("adm.llm.err.model_missing", locale), show_alert=True)
        return
    await _edit_panel(callback, *panel, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:mdltog:"), SuperAdminFilter())
async def cb_model_toggle(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """一键切换模型的多模态支持 (vision) 或思考档位支持 (reasoning)"""
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":", 3)
    model_id = _parse_cb_entity_id(callback.data)
    if model_id is None or len(parts) < 4 or parts[3] not in ("vision", "reasoning"):
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    field = "supports_vision" if parts[3] == "vision" else "supports_reasoning"
    async with session_factory() as session:
        model = await llm_repository.get_model(session, model_id)
        next_val = (not getattr(model, field)) if model else None
    if next_val is None:
        await callback.answer(t("adm.llm.err.model_missing", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        await llm_repository.update_model(session, model_id, **{field: next_val})
    async with session_factory() as session:
        updated = await llm_repository.get_model(session, model_id)
        panel = (
            (_render_model_text(updated, locale=locale), _build_model_keyboard(updated, locale=locale))
            if updated
            else None
        )
    if panel:
        await _edit_panel(callback, *panel, is_html=True)
    await callback.answer(t("adm.llm.toast.ability_updated", locale))


@admin_router.callback_query(F.data.startswith("adm:mdledit:"), SuperAdminFilter())
async def cb_model_edit_start(callback: CallbackQuery, state: FSMContext) -> None:
    """进入修改模型显示名称或三档积分单价的输入状态"""
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":", 3)
    model_id = _parse_cb_entity_id(callback.data)
    if model_id is None or len(parts) < 4 or parts[3] not in LLM_HUB_INPUT_FIELDS:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    key = parts[3]
    label, hint = get_llm_hub_input_field(key, locale)
    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(config_scope="llm_hub", config_key=key, model_id=model_id)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("adm.llm.btn.back_model", locale), callback_data=f"adm:mdl:{model_id}")]
        ]
    )
    await _edit_panel(
        callback,
        t("adm.llm.input.model_prompt", locale, label=html.escape(label), hint=hint),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:mdltest:"), SuperAdminFilter())
async def cb_model_test(
    callback: CallbackQuery,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """发起 1 token ping 测试验证模型与供应商连通性"""
    locale = resolve_admin_locale(callback)
    model_id = _parse_cb_entity_id(callback.data)
    if model_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    async with session_factory() as session:
        model = await llm_repository.get_model(session, model_id)
        snap = (
            model.model_key,
            model.provider.api_key_enc,
            model.provider.api_base,
            getattr(model.provider, "protocol", DEFAULT_LLM_PROTOCOL) or DEFAULT_LLM_PROTOCOL,
            model.display_name,
            _render_model_text(model, locale=locale),
            _build_model_keyboard(model, locale=locale),
        ) if (model and model.provider) else None
    if not snap:
        await callback.answer(t("adm.llm.err.model_or_prov_missing", locale), show_alert=True)
        return
    model_key, key_enc, api_base, protocol, disp_name, base_text, kb = snap
    await callback.answer()
    await _edit_panel(callback, f"{t('adm.llm.test.running', locale)}\n\n{base_text}", kb, is_html=True)
    try:
        api_key = decrypt_api_key(key_enc, locale=locale)
        await test_llm_triple(
            model_key, api_key, api_base, disp_name, protocol=protocol, locale=locale
        )
        await _edit_panel(callback, f"{t('adm.llm.test.ok', locale)}\n\n{base_text}", kb, is_html=True)
    except (LLMConfigError, LLMConfigValidationError) as exc:
        await _edit_panel(callback, f"❌ {html.escape(str(exc))}\n\n{base_text}", kb, is_html=True)


@admin_router.callback_query(F.data.startswith("adm:mdldel:"), SuperAdminFilter())
async def cb_model_delete_confirm(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """弹出删除模型二次确认提示"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    model_id = _parse_cb_entity_id(callback.data)
    if model_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    async with session_factory() as session:
        model = await llm_repository.get_model(session, model_id)
        meta = (model.display_name, model.model_key) if model else None
    if not meta:
        await callback.answer(t("adm.llm.err.model_missing", locale), show_alert=True)
        return
    disp_name, m_key = meta
    kb = _build_confirm_keyboard(
        t("adm.llm.del_model.confirm_btn", locale),
        f"adm:mdldelok:{model_id}",
        f"adm:mdl:{model_id}",
        locale=locale,
    )
    await _edit_panel(
        callback,
        t(
            "adm.llm.del_model.confirm_body",
            locale,
            name=html.escape(disp_name),
            key=html.escape(m_key),
        ),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:mdldelok:"), SuperAdminFilter())
async def cb_model_delete(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """确认删除模型并返回所属供应商详情页"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    model_id = _parse_cb_entity_id(callback.data)
    if model_id is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    async with session_factory() as session:
        model = await llm_repository.get_model(session, model_id)
        provider_id = model.provider_id if model else None
    if provider_id is None:
        await callback.answer(t("adm.llm.err.model_missing", locale), show_alert=True)
        return
    async with session_factory.begin() as session:
        await llm_repository.delete_model(session, model_id)
    async with session_factory() as session:
        provider = await llm_repository.get_provider(session, provider_id)
        panel = (
            (_render_provider_text(provider, locale=locale), _build_provider_keyboard(provider, locale=locale))
            if provider
            else None
        )
    await callback.answer(t("adm.llm.del_model.toast", locale))
    if panel:
        await _edit_panel(
            callback, f"{t('adm.llm.del_model.banner', locale)}\n\n{panel[0]}", panel[1], is_html=True
        )
    else:
        await _refresh_llmhub_panel(callback, session_factory, llm_repository, locale=locale)
