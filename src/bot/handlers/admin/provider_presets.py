"""超管私聊控制台：🌐 LLM 厂商预设快速创建、协议切换与远端 /models 拉取导入处理器。"""

import html

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.exc import IntegrityError

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminPanelInputState
from src.db.models import ChatLLMConfig
from src.db.repositories.llm import LLMRepository
from src.db.repositories.llm import llm_repo as default_llm_repo
from src.db.session import SessionFactory
from src.i18n import resolve_admin_locale, t
from src.services.billing import GLOBAL_CONFIG_CHAT_ID
from src.services.llm import (
    DEFAULT_LLM_PROTOCOL,
    SUPPORTED_LLM_PROTOCOLS,
    RemoteModelInfo,
    get_llm_protocol_label,
)
from src.services.llm_config import (
    LLMConfigError,
    LLMConfigValidationError,
    decrypt_api_key,
    fetch_provider_models,
)
from src.services.persona import truncate_label
from src.services.templates import get_llm_provider_template, load_llm_provider_templates

from .consts import get_llm_hub_input_field
from .llm_keyboards import _build_provider_keyboard, _render_provider_text
from .utils import (
    _build_pagination_row,
    _edit_panel,
    _grid_buttons,
    _paginate_items,
    _parse_cb_entity_id,
    _parse_cb_int,
)

_REMOTE_MODELS_PAGE_SIZE = 8


def _build_provider_preset_picker_keyboard(*, locale: str | None = None) -> InlineKeyboardMarkup:
    presets = load_llm_provider_templates(locale=locale)
    preset_btns = [
        InlineKeyboardButton(text=f"🏢 {tpl.name}", callback_data=f"adm:provadd_tpl:{tpl.id}")
        for tpl in presets
    ]
    rows = _grid_buttons(preset_btns, cols=2)
    rows.append(
        [
            InlineKeyboardButton(
                text=t("adm.llm.preset.btn_custom_openai", locale),
                callback_data="adm:provadd_custom:openai_compat",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=t("adm.llm.preset.btn_custom_anthropic", locale),
                callback_data="adm:provadd_custom:anthropic",
            ),
            InlineKeyboardButton(
                text=t("adm.llm.preset.btn_custom_gemini", locale),
                callback_data="adm:provadd_custom:gemini",
            ),
        ]
    )
    rows.append([InlineKeyboardButton(text=t("adm.llm.btn.back_hub", locale), callback_data="adm:llmhub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@admin_router.callback_query(F.data == "adm:provadd", SuperAdminFilter())
async def cb_provider_add_choose_preset(callback: CallbackQuery, state: FSMContext) -> None:
    """新增 LLM 供应商入口：展示厂商预设列表与自定义协议入口。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    await _edit_panel(
        callback,
        t("adm.llm.preset.choose_body", locale),
        _build_provider_preset_picker_keyboard(locale=locale),
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:provadd_tpl:"), SuperAdminFilter())
async def cb_provider_add_from_preset(callback: CallbackQuery, state: FSMContext) -> None:
    """选中 LLM 厂商预设后进入极简 Key 输入状态（支持可选自定义名称）。"""
    locale = resolve_admin_locale(callback)
    tpl_id = (callback.data or "").split(":", 2)[-1]
    tpl = get_llm_provider_template(tpl_id, locale=locale)
    if tpl is None:
        await callback.answer(t("adm.llm.preset.missing", locale), show_alert=True)
        return
    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(
        config_scope="llm_hub",
        config_key="add_provider_preset",
        preset_id=tpl.id,
        preset_name=tpl.name,
        preset_protocol=tpl.protocol,
        preset_api_base=tpl.api_base,
    )
    proto_label = get_llm_protocol_label(tpl.protocol, locale)
    examples = " / ".join(f"<code>{html.escape(m)}</code>" for m in tpl.example_models[:3])
    example_line = t("adm.llm.preset.examples", locale, examples=examples) if examples else ""
    hint_line = f"\n💡 {html.escape(tpl.hint)}" if tpl.hint else ""
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("adm.llm.btn.back_presets", locale), callback_data="adm:provadd")]
        ]
    )
    await _edit_panel(
        callback,
        t(
            "adm.llm.preset.quick_body",
            locale,
            name=html.escape(tpl.name),
            proto=html.escape(tpl.protocol),
            proto_label=html.escape(proto_label),
            api_base=html.escape(tpl.api_base),
            example_line=example_line,
            hint_line=hint_line,
        ),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:provadd_custom:"), SuperAdminFilter())
async def cb_provider_add_custom(callback: CallbackQuery, state: FSMContext) -> None:
    """选择自定义协议进入 3 行供应商输入状态。"""
    locale = resolve_admin_locale(callback)
    proto = (callback.data or "").split(":", 2)[-1]
    if proto not in SUPPORTED_LLM_PROTOCOLS:
        proto = DEFAULT_LLM_PROTOCOL
    proto_label = get_llm_protocol_label(proto, locale)
    label, hint = get_llm_hub_input_field("add_provider", locale)
    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(
        config_scope="llm_hub",
        config_key="add_provider",
        custom_protocol=proto,
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("adm.llm.btn.back_presets", locale), callback_data="adm:provadd")]
        ]
    )
    await _edit_panel(
        callback,
        t(
            "adm.llm.preset.custom_body",
            locale,
            label=html.escape(label),
            proto_label=html.escape(proto_label),
            hint=hint,
        ),
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:provproto:"), SuperAdminFilter())
async def cb_provider_cycle_protocol(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """一键循环切换供应商底层协议（openai_compat / anthropic / gemini）。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    pid = _parse_cb_entity_id(callback.data)
    if pid is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    next_proto: str | None = None
    async with session_factory.begin() as session:
        prov = await llm_repository.get_provider(session, pid)
        if prov is not None:
            cur = getattr(prov, "protocol", DEFAULT_LLM_PROTOCOL) or DEFAULT_LLM_PROTOCOL
            idx = SUPPORTED_LLM_PROTOCOLS.index(cur) if cur in SUPPORTED_LLM_PROTOCOLS else 0
            next_proto = SUPPORTED_LLM_PROTOCOLS[(idx + 1) % len(SUPPORTED_LLM_PROTOCOLS)]
            await llm_repository.update_provider(session, pid, protocol=next_proto)
    if next_proto is None:
        await callback.answer(t("adm.llm.err.prov_missing", locale), show_alert=True)
        return
    async with session_factory() as session:
        fresh = await llm_repository.get_provider(session, pid)
        panel = (
            (_render_provider_text(fresh, locale=locale), _build_provider_keyboard(fresh, locale=locale))
            if fresh
            else None
        )
    if panel:
        await _edit_panel(callback, *panel, is_html=True)
    await callback.answer(
        t("adm.llm.preset.proto_switched", locale, label=get_llm_protocol_label(next_proto, locale))
    )


def _render_remote_models_panel(
    provider_id: int,
    provider_name: str,
    remote_models: list[dict[str, str]],
    existing_keys: set[str],
    page: int,
    notice: str = "",
    quick_bind_model: tuple[int, str] | None = None,
    *,
    locale: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    page_items, cur_page, total_pages = _paginate_items(
        remote_models, page, _REMOTE_MODELS_PAGE_SIZE
    )
    rows: list[list[InlineKeyboardButton]] = []
    if quick_bind_model is not None:
        mid_val, m_label = quick_bind_model
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("adm.llm.btn.set_global_main_named", locale, name=truncate_label(m_label, 18)),
                    callback_data=f"adm:llmbind:{GLOBAL_CONFIG_CHAT_ID}:main:{mid_val}",
                )
            ]
        )
    for idx, item in enumerate(page_items):
        global_idx = cur_page * _REMOTE_MODELS_PAGE_SIZE + idx
        mid = item["id"]
        badge = "✅ " if mid in existing_keys else "➕ "
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{badge}{truncate_label(mid, 36)}",
                    callback_data=f"adm:provmdlpick:{provider_id}:{global_idx}:{cur_page}",
                )
            ]
        )
    nav_row = _build_pagination_row(
        cur_page, total_pages, f"adm:provmodels:{provider_id}", locale=locale
    )
    if nav_row:
        rows.append(nav_row)
    rows.append(
        [
            InlineKeyboardButton(
                text=t("adm.llm.remote.btn_refresh", locale),
                callback_data=f"adm:provmodels_refresh:{provider_id}",
            ),
            InlineKeyboardButton(
                text=t("adm.llm.btn.back_prov", locale), callback_data=f"adm:prov:{provider_id}"
            ),
        ]
    )
    header = f"{notice}\n\n" if notice else ""
    text = t(
        "adm.llm.remote.body",
        locale,
        header=header,
        name=html.escape(provider_name),
        total=len(remote_models),
        page=cur_page + 1,
        pages=total_pages,
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _load_or_fetch_remote_models(
    state: FSMContext,
    session_factory: SessionFactory,
    repo: LLMRepository,
    provider_id: int,
    *,
    force_refresh: bool = False,
    locale: str | None = None,
) -> tuple[str, list[dict[str, str]], set[str]]:
    async with session_factory() as session:
        provider = await repo.get_provider(session, provider_id)
        if provider is None:
            raise LLMConfigValidationError(t("adm.llm.err.prov_missing", locale))
        prov_name = provider.name
        proto = getattr(provider, "protocol", DEFAULT_LLM_PROTOCOL) or DEFAULT_LLM_PROTOCOL
        api_base = provider.api_base
        key_enc = provider.api_key_enc
        existing_keys = {m.model_key for m in (provider.models or [])}

    data = await state.get_data()
    cached = data.get("remote_models_cache")
    cached_pid = data.get("remote_models_provider_id")
    if not force_refresh and cached_pid == provider_id and isinstance(cached, list) and cached:
        return prov_name, cached, existing_keys

    api_key = decrypt_api_key(key_enc, locale=locale)
    fetched: list[RemoteModelInfo] = await fetch_provider_models(
        api_base=api_base, api_key=api_key, protocol=proto, locale=locale
    )
    serialized = [{"id": m.id, "display_name": m.effective_display_name} for m in fetched]
    await state.update_data(remote_models_provider_id=provider_id, remote_models_cache=serialized)
    return prov_name, serialized, existing_keys


@admin_router.callback_query(
    F.data.startswith("adm:provmodels:") | F.data.startswith("adm:provmodels_refresh:"),
    SuperAdminFilter(),
)
async def cb_provider_fetch_models(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """拉取并分页展示供应商远端 /models 列表，支持点选一键导入。"""
    locale = resolve_admin_locale(callback)
    is_refresh = (callback.data or "").startswith("adm:provmodels_refresh:")
    pid = _parse_cb_entity_id(callback.data)
    page = 0 if is_refresh else max(0, _parse_cb_int(callback.data, 3) or 0)
    if pid is None:
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    await callback.answer(t("adm.llm.remote.fetching", locale))
    try:
        prov_name, remote_models, existing_keys = await _load_or_fetch_remote_models(
            state, session_factory, llm_repository, pid, force_refresh=is_refresh, locale=locale
        )
    except (LLMConfigError, LLMConfigValidationError) as exc:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=t("adm.llm.btn.manual_add_model", locale), callback_data=f"adm:mdladd:{pid}")],
                [InlineKeyboardButton(text=t("adm.llm.btn.back_prov", locale), callback_data=f"adm:prov:{pid}")],
            ]
        )
        await _edit_panel(
            callback,
            t("adm.llm.remote.fetch_fail", locale, err=html.escape(str(exc))),
            kb,
            is_html=True,
        )
        return
    if not remote_models:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=t("adm.llm.btn.manual_add_model", locale), callback_data=f"adm:mdladd:{pid}")],
                [InlineKeyboardButton(text=t("adm.llm.btn.back_prov", locale), callback_data=f"adm:prov:{pid}")],
            ]
        )
        await _edit_panel(callback, t("adm.llm.remote.empty", locale), kb, is_html=True)
        return
    text, kb = _render_remote_models_panel(
        pid, prov_name, remote_models, existing_keys, page, locale=locale
    )
    await _edit_panel(callback, text, kb, is_html=True)


@admin_router.callback_query(F.data.startswith("adm:provmdlpick:"), SuperAdminFilter())
async def cb_provider_pick_remote_model(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """点击远端模型条目快速导入至当前供应商（已存在则幂等跳过）。"""
    locale = resolve_admin_locale(callback)
    pid = _parse_cb_int(callback.data, 2)
    idx = _parse_cb_int(callback.data, 3)
    page = max(0, _parse_cb_int(callback.data, 4) or 0)
    data = await state.get_data()
    cached = data.get("remote_models_cache")
    if (
        pid is None
        or idx is None
        or data.get("remote_models_provider_id") != pid
        or not isinstance(cached, list)
        or not (0 <= idx < len(cached))
    ):
        await callback.answer(t("adm.llm.remote.cache_expired", locale), show_alert=True)
        return

    picked = cached[idx]
    model_key = str(picked["id"] or "").strip()
    if not model_key or len(model_key) > 128:
        await callback.answer(t("adm.llm.remote.id_invalid", locale), show_alert=True)
        return
    display_name = (str(picked.get("display_name") or "").strip() or model_key)[:128]
    created_id: int | None = None
    try:
        async with session_factory.begin() as session:
            created = await llm_repository.create_model(
                session, provider_id=pid, model_key=model_key, display_name=display_name
            )
            raw_id = getattr(created, "id", None)
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                created_id = raw_id
        notice = t("adm.llm.remote.imported", locale, key=html.escape(model_key))
        toast = t("adm.llm.remote.toast_imported", locale)
    except IntegrityError:
        notice = t("adm.llm.remote.exists", locale, key=html.escape(model_key))
        toast = t("adm.llm.remote.toast_exists", locale)

    quick_bind_model: tuple[int, str] | None = None
    async with session_factory() as session:
        provider = await llm_repository.get_provider(session, pid)
        prov_name = provider.name if provider else t("adm.llm.remote.default_prov", locale)
        existing_keys = {m.model_key for m in (provider.models or [])} if provider else set()
        if created_id is not None:
            try:
                binding = await llm_repository.get_binding(session, GLOBAL_CONFIG_CHAT_ID)
                if binding is None or (
                    isinstance(binding, ChatLLMConfig) and binding.main_model_id is None
                ):
                    quick_bind_model = (created_id, display_name)
                    notice += t("adm.llm.remote.bind_main_tip", locale)
            except Exception:
                pass
    text, kb = _render_remote_models_panel(
        pid,
        prov_name,
        cached,
        existing_keys,
        page,
        notice=notice,
        quick_bind_model=quick_bind_model,
        locale=locale,
    )
    await _edit_panel(callback, text, kb, is_html=True)
    await callback.answer(toast)
