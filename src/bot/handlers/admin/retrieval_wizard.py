"""超管私聊控制台：🧠 Embedding / Rerank 厂商接入向导、连通性测试与清空存量向量处理器。"""

import html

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
    kind = (callback.data or "").split(":", 3)[-1]
    if kind not in ("embed", "rerank"):
        await callback.answer("参数错误", show_alert=True)
        return
    if kind == "embed":
        presets = load_embedding_provider_templates()
        title = "🧭 <b>Embedding 厂商接入向导</b>"
        desc = (
            f"当前数据库向量列维度：<code>{get_db_embedding_dimensions()} 维</code>。\n"
            "请选择你要接入的厂商（自动预填接口地址与推荐模型；Cloudflare 只需填写 Account ID 与 Token）："
        )
    else:
        presets = load_rerank_provider_templates()
        title = "🧭 <b>Rerank 厂商接入向导</b>"
        desc = (
            "请选择你要接入的 Rerank 厂商（自动适配 Cloudflare / DashScope / Voyage / 标准 /rerank 协议）："
        )
    btns = [
        InlineKeyboardButton(text=f"🏢 {tpl.name}", callback_data=f"adm:ret:tpl:{kind}:{tpl.id}")
        for tpl in presets
    ]
    rows = _grid_buttons(btns, cols=2)
    rows.append([InlineKeyboardButton(text="🔙 返回向量与检索", callback_data="adm:gc:c:retrieval")])
    await _edit_panel(callback, f"{title}\n\n{desc}", InlineKeyboardMarkup(inline_keyboard=rows), is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:ret:tpl:"), SuperAdminFilter())
async def cb_retrieval_wizard_select_template(callback: CallbackQuery, state: FSMContext) -> None:
    """选中具体厂商模板后引导输入凭据（Cloudflare 需 Account ID + Token，其余仅需 Key）。"""
    parts = (callback.data or "").split(":", 4)
    if len(parts) < 5 or parts[3] not in ("embed", "rerank"):
        await callback.answer("参数错误", show_alert=True)
        return
    kind, tpl_id = parts[3], parts[4]
    tpl = (
        get_embedding_provider_template(tpl_id)
        if kind == "embed"
        else get_rerank_provider_template(tpl_id)
    )
    if tpl is None:
        await callback.answer("厂商模板不存在", show_alert=True)
        return

    await state.clear()
    await state.set_state(AdminRetrievalWizardState.waiting_credentials)
    await state.update_data(wizard_kind=kind, wizard_tpl_id=tpl_id)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 返回厂商列表", callback_data=f"adm:ret:wiz:{kind}")]]
    )
    kind_label = "Embedding" if kind == "embed" else "Rerank"
    hint_line = f"\n💡 {html.escape(tpl.hint)}" if tpl.hint else ""
    if tpl.requires_account_id:
        input_guide = (
            "请按 <b>2~3 行</b> 发送凭据（发送后原消息自动撤回）：\n"
            "第 1 行：Cloudflare <code>Account ID</code>\n"
            "第 2 行：Cloudflare <code>API Token</code>\n"
            f"第 3 行（可选）：覆盖模型 ID（默认 <code>{html.escape(tpl.default_model)}</code>）"
        )
        base_disp = html.escape(tpl.api_base_template)
    else:
        key_hint = (
            "第 1 行：<code>API Key</code>（本地 Ollama 可发 <code>-</code> 留空）\n"
            if (kind == "embed" and tpl.id == "ollama")
            else "第 1 行：<code>API Key</code>（必填）\n"
        )
        input_guide = (
            "请发送 <b>1~2 行</b>（发送后原消息自动撤回）：\n"
            f"{key_hint}"
            f"第 2 行（可选）：覆盖模型 ID（默认 <code>{html.escape(tpl.default_model)}</code>）"
        )
        base_disp = html.escape(tpl.api_base)

    dim_warn = ""
    if kind == "embed":
        db_dim = get_db_embedding_dimensions()
        if tpl.default_dimensions != db_dim:
            dim_warn = (
                f"\n⚠️ 注意：该推荐模型默认输出 <code>{tpl.default_dimensions}</code> 维，"
                f"当前数据库列为 <code>{db_dim}</code> 维，请确保模型维度一致。"
            )

    await _edit_panel(
        callback,
        f"🧭 <b>{kind_label} 向导 — {html.escape(tpl.name)}</b>\n\n"
        f"- 接口地址：<code>{base_disp}</code>\n"
        f"- 推荐模型：<code>{html.escape(tpl.default_model)}</code>{dim_warn}{hint_line}\n\n"
        f"{input_guide}\n\n发送 /cancel 可取消。",
        kb,
        is_html=True,
    )
    await callback.answer()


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
    data = await state.get_data()
    kind = str(data.get("wizard_kind") or "")
    tpl_id = str(data.get("wizard_tpl_id") or "")
    tpl = (
        get_embedding_provider_template(tpl_id)
        if kind == "embed"
        else get_rerank_provider_template(tpl_id)
    )
    if tpl is None:
        await state.clear()
        await safe_send_message(message.bot, message.chat.id, "⚠️ 向导状态已失效，请重新进入。", parse_mode=None)
        return

    lines = [ln.strip() for ln in (message.text or "").strip().splitlines() if ln.strip()]
    if tpl.requires_account_id:
        if len(lines) < 2:
            await safe_send_message(
                message.bot,
                message.chat.id,
                "❌ 请至少发送 2 行（第 1 行 Account ID，第 2 行 API Token，可选第 3 行模型 ID），或发送 /cancel 取消。",
                parse_mode=None,
            )
            return
        account_id, api_key = lines[0], lines[1]
        model = lines[2] if len(lines) >= 3 else tpl.default_model
        api_base = tpl.resolve_api_base(account_id)
    else:
        allow_empty_key = kind == "embed" and tpl.id == "ollama"
        if not lines:
            tip = "（本地 Ollama 可发送 - 留空）" if allow_empty_key else ""
            await safe_send_message(
                message.bot,
                message.chat.id,
                f"❌ 请输入 API Key{tip}，或发送 /cancel 取消。",
                parse_mode=None,
            )
            return
        raw_key = lines[0]
        if raw_key in ("-", "无", "none", "None", "NONE"):
            if not allow_empty_key:
                await safe_send_message(
                    message.bot,
                    message.chat.id,
                    "❌ 该服务商需要填写有效的 API Key，不可留空；请重新发送或 /cancel 取消。",
                    parse_mode=None,
                )
                return
            api_key = ""
        else:
            api_key = raw_key
        model = lines[1] if len(lines) >= 2 else tpl.default_model
        api_base = tpl.resolve_api_base()

    # 写入前先完成全量字段与加密密钥预检，避免部分键落库
    try:
        if api_key:
            enc_issue = check_encryption_key()
            if enc_issue:
                raise GlobalConfigValidationError(f"无法加密保存 API Key：{enc_issue}")
        if kind == "embed":
            pending_updates = [
                ("embedding_api_base", validate_typed_config_value(GLOBAL_CONFIG_SPECS["embedding_api_base"], api_base)),
                ("embedding_api_key", validate_typed_config_value(GLOBAL_CONFIG_SPECS["embedding_api_key"], api_key)),
                ("embedding_model", validate_typed_config_value(GLOBAL_CONFIG_SPECS["embedding_model"], model)),
                (
                    "embedding_query_instruction",
                    validate_typed_config_value(
                        GLOBAL_CONFIG_SPECS["embedding_query_instruction"],
                        tpl.default_query_instruction,
                    ),
                ),
            ]
        else:
            pending_updates = [
                ("rerank_api_base", validate_typed_config_value(GLOBAL_CONFIG_SPECS["rerank_api_base"], api_base)),
                ("rerank_api_key", validate_typed_config_value(GLOBAL_CONFIG_SPECS["rerank_api_key"], api_key)),
                ("rerank_model", validate_typed_config_value(GLOBAL_CONFIG_SPECS["rerank_model"], model)),
            ]
        for cfg_key, cfg_val in pending_updates:
            await config_store.set_value(session_factory, cfg_key, cfg_val)
    except GlobalConfigValidationError as exc:
        await safe_send_message(
            message.bot, message.chat.id, f"❌ 保存失败：{exc}\n请重新发送或 /cancel 取消。", parse_mode=None
        )
        return

    await state.clear()
    stats = await _load_retrieval_stats_safe(session_factory, config_store)
    label = "Embedding" if kind == "embed" else "Rerank"
    snap_after = config_store.get()
    is_enabled = snap_after.embedding_enabled if kind == "embed" else snap_after.rerank_enabled
    switch_tip = (
        f"⚠️ <b>注意：当前 {label} 总开关仍为关闭状态</b>，请先点击下方「🔌 测试 {label}」确认连通，再点击「⚡ 一键开启 {label}」使其生效！"
        if not is_enabled
        else f"💡 建议点击下方「🔌 测试 {label}」验证新配置连通性。"
    )
    prefix = (
        f"✅ <b>{label} 已按 {html.escape(tpl.name)} 模板保存！</b>（原密钥消息已尝试撤回）\n"
        f"• API Base：<code>{html.escape(api_base)}</code>\n"
        f"• 模型：<code>{html.escape(model)}</code>\n"
        f"{switch_tip}"
    )
    await _send_panel_message(
        message.bot,
        message.chat.id,
        f"{prefix}\n\n{_render_gcfg_category_text('retrieval', config_store, retrieval_stats=stats)}",
        reply_markup=_build_gcfg_category_keyboard("retrieval", config_store),
        is_html=True,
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
    kind = (callback.data or "").split(":", 3)[-1]
    if kind not in ("embed", "rerank"):
        await callback.answer("参数错误", show_alert=True)
        return
    await callback.answer("🔌 正在发起连通性测试…")
    snap = config_store.get()
    if kind == "embed":
        try:
            test_svc = EmbeddingService(
                model=snap.embedding_model,
                api_base=snap.embedding_api_base,
                api_key=snap.embedding_api_key,
            )
            dim, elapsed = await test_svc.test_connection()
            prefix = f"✅ <b>Embedding 连通性测试通过！</b>（实际维度：<code>{dim} 维</code>，与库列一致，耗时 <code>{elapsed:.2f}s</code>）"
            if not snap.embedding_enabled:
                prefix += "\n⚠️ <b>提示：Embedding 总开关当前尚未开启</b>，请点击下方「⚡ 一键开启 Embedding」使其生效！"
        except Exception as exc:
            prefix = f"❌ <b>Embedding 连通性测试失败</b>：{html.escape(str(exc))}"
    else:
        try:
            top_score, elapsed = await test_rerank_connection(
                snap.rerank_api_base, snap.rerank_api_key, snap.rerank_model
            )
            prefix = f"✅ <b>Rerank 连通性测试通过！</b>（Top1 得分 <code>{top_score:.4f}</code>，耗时 <code>{elapsed:.2f}s</code>）"
            if not snap.rerank_enabled:
                prefix += "\n⚠️ <b>提示：Rerank 总开关当前尚未开启</b>，请点击下方「⚡ 一键开启 Rerank」使其生效！"
        except Exception as exc:
            prefix = f"❌ <b>Rerank 连通性测试失败</b>：{html.escape(str(exc))}"
    await _refresh_category_panel(
        callback, "retrieval", config_store, session_factory=session_factory, prefix=prefix
    )


@admin_router.callback_query(F.data == "adm:ret:clearvec", SuperAdminFilter())
async def cb_retrieval_clear_vectors_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    """弹出清空存量向量的二次确认面板。"""
    await state.clear()
    kb = _build_confirm_keyboard("⚠️ 确认清空全部存量向量", "adm:ret:clearvecok", "adm:gc:c:retrieval")
    await _edit_panel(
        callback,
        "🧹 <b>确认清空全部存量向量？</b>\n\n"
        "此操作会将所有历史分块的 <code>embedding</code> 置空（<b>不会删除任何原始消息与纯文本分块，BM25 全文检索完全不受影响</b>）。\n"
        "清空后若 Embedding 开关处于开启状态，后台 <code>EmbeddingWorker</code> 将按当前新模型从新到旧自动重新补齐。",
        kb,
        is_html=True,
    )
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
    async with session_factory.begin() as session:
        cleared = await chunk_repository.clear_all_embeddings(session)
    prefix = f"✅ 已清空 <code>{cleared}</code> 条分块的存量向量（BM25 全文分块保留完好）。"
    await _refresh_category_panel(
        callback, "retrieval", config_store, session_factory=session_factory, prefix=prefix
    )
    await callback.answer(f"已清空 {cleared} 条向量")
