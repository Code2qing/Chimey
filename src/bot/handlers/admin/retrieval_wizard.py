"""超管私聊控制台：🧠 Embedding / Rerank 厂商接入向导、连通性测试与清空存量向量处理器。"""

import html
from typing import Any

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.bot.filters.admin import SuperAdminFilter
from src.bot.handlers.admin import admin_router
from src.bot.states import AdminRetrievalWizardState
from src.bot.utils.sender import safe_send_message
from src.db.repositories import DialogueChunkRepository
from src.db.repositories import chunk_repo as default_chunk_repo
from src.db.session import SessionFactory, get_db_embedding_dimensions
from src.i18n import resolve_admin_locale, t
from src.services.embedding import EmbeddingService
from src.services.global_config import GlobalConfigStore, global_config_store
from src.services.global_config_schema import (
    GLOBAL_CONFIG_SPECS,
    GlobalConfigValidationError,
    validate_typed_config_value,
)
from src.services.llm_config import check_encryption_key
from src.services.rerank import test_rerank_connection
from src.services.templates import (
    get_embedding_provider_template,
    get_rerank_provider_template,
    load_embedding_provider_templates,
    load_rerank_provider_templates,
)

from .global_config import _load_retrieval_stats_safe, _refresh_category_panel
from .global_config_keyboards import (
    _build_gcfg_category_keyboard,
    _render_gcfg_category_text,
)
from .utils import _build_confirm_keyboard, _edit_panel, _grid_buttons, _send_panel_message


async def _delete_secret_safe(message: Message) -> None:
    try:
        await message.delete()
    except Exception:
        pass


@admin_router.callback_query(F.data.startswith("adm:ret:wiz:"), SuperAdminFilter())
async def cb_retrieval_wizard_choose_vendor(callback: CallbackQuery, state: FSMContext) -> None:
    """选择 Embedding 或 Rerank 接入厂商预设。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    kind = (callback.data or "").split(":", 3)[-1]
    if kind not in ("embed", "rerank"):
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    if kind == "embed":
        presets = load_embedding_provider_templates(locale=locale)
        title = t("ret.wiz.embed_title", locale)
        desc = t("ret.wiz.embed_desc", locale, dim=get_db_embedding_dimensions())
    else:
        presets = load_rerank_provider_templates(locale=locale)
        title = t("ret.wiz.rerank_title", locale)
        desc = t("ret.wiz.rerank_desc", locale)
    btns = [
        InlineKeyboardButton(text=f"🏢 {tpl.name}", callback_data=f"adm:ret:tpl:{kind}:{tpl.id}")
        for tpl in presets
    ]
    rows = _grid_buttons(btns, cols=2)
    rows.append([InlineKeyboardButton(text=t("ret.wiz.btn_back_ret", locale), callback_data="adm:gc:c:retrieval")])
    await _edit_panel(callback, f"{title}\n\n{desc}", InlineKeyboardMarkup(inline_keyboard=rows), is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ret:tpl:"), SuperAdminFilter())
async def cb_retrieval_wizard_select_template(callback: CallbackQuery, state: FSMContext) -> None:
    """选中具体厂商模板后引导输入凭据（Cloudflare 需 Account ID + Token，其余仅需 Key）。"""
    locale = resolve_admin_locale(callback)
    parts = (callback.data or "").split(":", 4)
    if len(parts) < 5 or parts[3] not in ("embed", "rerank"):
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    kind, tpl_id = parts[3], parts[4]
    tpl = (
        get_embedding_provider_template(tpl_id, locale=locale)
        if kind == "embed"
        else get_rerank_provider_template(tpl_id, locale=locale)
    )
    if tpl is None:
        await callback.answer(t("ret.wiz.tpl_missing", locale), show_alert=True)
        return

    await state.clear()
    await state.set_state(AdminRetrievalWizardState.waiting_credentials)
    await state.update_data(wizard_kind=kind, wizard_tpl_id=tpl_id)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("ret.wiz.btn_back_vendors", locale), callback_data=f"adm:ret:wiz:{kind}")]
        ]
    )
    kind_label = "Embedding" if kind == "embed" else "Rerank"
    hint_line = f"\n💡 {html.escape(tpl.hint)}" if tpl.hint else ""
    if tpl.requires_account_id:
        input_guide = t("ret.wiz.guide_cf", locale, model=html.escape(tpl.default_model))
        base_disp = html.escape(tpl.api_base_template)
    else:
        key_hint = (
            t("ret.wiz.key_ollama", locale)
            if (kind == "embed" and tpl.id == "ollama")
            else t("ret.wiz.key_required", locale)
        )
        input_guide = t(
            "ret.wiz.guide_std",
            locale,
            key_hint=key_hint,
            model=html.escape(tpl.default_model),
        )
        base_disp = html.escape(tpl.api_base)

    dim_warn = ""
    if kind == "embed":
        db_dim = get_db_embedding_dimensions()
        if tpl.default_dimensions != db_dim:
            dim_warn = t("ret.wiz.dim_warn", locale, tpl_dim=tpl.default_dimensions, db_dim=db_dim)

    await _edit_panel(
        callback,
        t(
            "ret.wiz.tpl_body",
            locale,
            kind=kind_label,
            name=html.escape(tpl.name),
            api_base=base_disp,
            model=html.escape(tpl.default_model),
            dim_warn=dim_warn,
            hint_line=hint_line,
            input_guide=input_guide,
        ),
        kb,
        is_html=True,
    )
    await callback.answer()


def _parse_wizard_credentials(
    tpl: Any, kind: str, lines: list[str], locale: str
) -> tuple[str, str, str] | str:
    """解析向导多行凭据输入，成功返回 `(api_base, api_key, model)`，失败返回错误文案。"""
    if tpl.requires_account_id:
        if len(lines) < 2:
            return t("ret.wiz.err_cf_lines", locale)
        account_id, api_key = lines[0], lines[1]
        model = lines[2] if len(lines) >= 3 else tpl.default_model
        return tpl.resolve_api_base(account_id), api_key, model

    allow_empty_key = kind == "embed" and tpl.id == "ollama"
    if not lines:
        tip = t("ret.wiz.ollama_tip", locale) if allow_empty_key else ""
        return t("ret.wiz.err_empty_key", locale, tip=tip)
    raw_key = lines[0]
    if raw_key in ("-", "无", "none", "None", "NONE"):
        if not allow_empty_key:
            return t("ret.wiz.err_key_required", locale)
        api_key = ""
    else:
        api_key = raw_key
    model = lines[1] if len(lines) >= 2 else tpl.default_model
    return tpl.resolve_api_base(), api_key, model


def _build_wizard_updates(
    kind: str, tpl: Any, api_base: str, api_key: str, model: str, locale: str
) -> list[tuple[str, Any]]:
    """校验并组装检索向导待持久化的 `(key, value)` 列表。"""
    if api_key:
        enc_issue = check_encryption_key()
        if enc_issue:
            raise GlobalConfigValidationError(t("ret.wiz.err_encrypt", locale, issue=enc_issue))
    if kind == "embed":
        raw_pairs = [
            ("embedding_api_base", api_base),
            ("embedding_api_key", api_key),
            ("embedding_model", model),
            ("embedding_query_instruction", tpl.default_query_instruction),
        ]
    else:
        raw_pairs = [
            ("rerank_api_base", api_base),
            ("rerank_api_key", api_key),
            ("rerank_model", model),
        ]
    return [
        (cfg_key, validate_typed_config_value(GLOBAL_CONFIG_SPECS[cfg_key], raw_val, locale=locale))
        for cfg_key, raw_val in raw_pairs
    ]


async def _send_wizard_saved_panel(
    message: Message,
    config_store: GlobalConfigStore,
    session_factory: SessionFactory,
    kind: str,
    tpl: Any,
    api_base: str,
    model: str,
    locale: str,
) -> None:
    """保存向导配置后回发带引导提示的检索配置面板。"""
    stats = await _load_retrieval_stats_safe(session_factory, config_store)
    label = "Embedding" if kind == "embed" else "Rerank"
    snap_after = config_store.get()
    is_enabled = snap_after.embedding_enabled if kind == "embed" else snap_after.rerank_enabled
    switch_tip = (
        t("ret.wiz.tip_enable", locale, label=label)
        if not is_enabled
        else t("ret.wiz.tip_test", locale, label=label)
    )
    prefix = t(
        "ret.wiz.saved_prefix",
        locale,
        label=label,
        name=html.escape(tpl.name),
        api_base=html.escape(api_base),
        model=html.escape(model),
        switch_tip=switch_tip,
    )
    body = _render_gcfg_category_text("retrieval", config_store, retrieval_stats=stats, locale=locale)
    await _send_panel_message(
        message.bot,
        message.chat.id,
        f"{prefix}\n\n{body}",
        reply_markup=_build_gcfg_category_keyboard("retrieval", config_store, locale=locale),
        is_html=True,
    )


@admin_router.message(
    AdminRetrievalWizardState.waiting_credentials,
    SuperAdminFilter(),
    F.chat.type == "private",
    F.text,
)
async def handle_retrieval_wizard_input(
    message: Message,
    state: FSMContext,
    session_factory: SessionFactory,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """解析向导凭据输入，自动组装 URL 并批量保存 Embedding / Rerank 配置。"""
    await _delete_secret_safe(message)
    locale = resolve_admin_locale(message, config_store=config_store)
    data = await state.get_data()
    kind = str(data.get("wizard_kind") or "")
    tpl_id = str(data.get("wizard_tpl_id") or "")
    tpl = (
        get_embedding_provider_template(tpl_id, locale=locale)
        if kind == "embed"
        else get_rerank_provider_template(tpl_id, locale=locale)
    )
    if tpl is None:
        await state.clear()
        await safe_send_message(
            message.bot, message.chat.id, t("ret.wiz.state_expired", locale), parse_mode=None
        )
        return

    lines = [ln.strip() for ln in (message.text or "").strip().splitlines() if ln.strip()]
    parsed = _parse_wizard_credentials(tpl, kind, lines, locale)
    if isinstance(parsed, str):
        await safe_send_message(message.bot, message.chat.id, parsed, parse_mode=None)
        return
    api_base, api_key, model = parsed

    try:
        pending_updates = _build_wizard_updates(kind, tpl, api_base, api_key, model, locale)
        for cfg_key, cfg_val in pending_updates:
            await config_store.set_value(session_factory, cfg_key, cfg_val, locale=locale)
    except GlobalConfigValidationError as exc:
        await safe_send_message(
            message.bot, message.chat.id, t("ret.wiz.err_save", locale, err=exc), parse_mode=None
        )
        return

    await state.clear()
    await _send_wizard_saved_panel(
        message, config_store, session_factory, kind, tpl, api_base, model, locale
    )


@admin_router.callback_query(F.data.startswith("adm:ret:test:"), SuperAdminFilter())
async def cb_retrieval_test_connection(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    config_store: GlobalConfigStore = global_config_store,
) -> None:
    """实测 Embedding（含维度校验）或 Rerank 连通性。"""
    await state.clear()
    locale = resolve_admin_locale(callback, config_store=config_store)
    kind = (callback.data or "").split(":", 3)[-1]
    if kind not in ("embed", "rerank"):
        await callback.answer(t("gcfg.err.param", locale), show_alert=True)
        return
    await callback.answer(t("ret.test.starting", locale))
    snap = config_store.get()
    if kind == "embed":
        try:
            test_svc = EmbeddingService(
                model=snap.embedding_model,
                api_base=snap.embedding_api_base,
                api_key=snap.embedding_api_key,
            )
            dim, elapsed = await test_svc.test_connection(locale=locale)
            prefix = t("ret.test.embed_ok", locale, dim=dim, elapsed=elapsed)
            if not snap.embedding_enabled:
                prefix += t("ret.test.embed_enable_tip", locale)
        except Exception as exc:
            prefix = t("ret.test.embed_fail", locale, err=html.escape(str(exc)))
    else:
        try:
            top_score, elapsed = await test_rerank_connection(
                snap.rerank_api_base, snap.rerank_api_key, snap.rerank_model, locale=locale
            )
            prefix = t("ret.test.rerank_ok", locale, score=top_score, elapsed=elapsed)
            if not snap.rerank_enabled:
                prefix += t("ret.test.rerank_enable_tip", locale)
        except Exception as exc:
            prefix = t("ret.test.rerank_fail", locale, err=html.escape(str(exc)))
    await _refresh_category_panel(
        callback, "retrieval", config_store, session_factory=session_factory, prefix=prefix, locale=locale
    )


@admin_router.callback_query(F.data == "adm:ret:clearvec", SuperAdminFilter())
async def cb_retrieval_clear_vectors_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    """弹出清空存量向量的二次确认面板。"""
    await state.clear()
    locale = resolve_admin_locale(callback)
    kb = _build_confirm_keyboard(
        t("ret.clear.confirm_btn", locale),
        "adm:ret:clearvecok",
        "adm:gc:c:retrieval",
        locale=locale,
    )
    await _edit_panel(callback, t("ret.clear.confirm_body", locale), kb, is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data == "adm:ret:clearvecok", SuperAdminFilter())
async def cb_retrieval_clear_vectors_exec(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    config_store: GlobalConfigStore = global_config_store,
    chunk_repository: DialogueChunkRepository = default_chunk_repo,
) -> None:
    """确认清空所有分块向量并刷新检索面板。"""
    await state.clear()
    locale = resolve_admin_locale(callback, config_store=config_store)
    async with session_factory.begin() as session:
        cleared = await chunk_repository.clear_all_embeddings(session)
    prefix = t("ret.clear.done_prefix", locale, count=cleared)
    await _refresh_category_panel(
        callback, "retrieval", config_store, session_factory=session_factory, prefix=prefix, locale=locale
    )
    await callback.answer(t("ret.clear.done_toast", locale, count=cleared))
