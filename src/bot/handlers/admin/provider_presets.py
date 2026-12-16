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
from src.services.billing import GLOBAL_CONFIG_CHAT_ID
from src.services.llm import (
    DEFAULT_LLM_PROTOCOL,
    LLM_PROTOCOL_LABELS,
    SUPPORTED_LLM_PROTOCOLS,
    RemoteModelInfo,
)
from src.services.llm_config import (
    LLMConfigError,
    LLMConfigValidationError,
    decrypt_api_key,
    fetch_provider_models,
)
from src.services.persona import truncate_label
from src.services.templates import get_llm_provider_template, load_llm_provider_templates

from .consts import LLM_HUB_INPUT_FIELDS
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


def _build_provider_preset_picker_keyboard() -> InlineKeyboardMarkup:
    presets = load_llm_provider_templates()
    preset_btns = [
        InlineKeyboardButton(text=f"🏢 {tpl.name}", callback_data=f"adm:provadd_tpl:{tpl.id}")
        for tpl in presets
    ]
    rows = _grid_buttons(preset_btns, cols=2)
    rows.append(
        [
            InlineKeyboardButton(
                text="🛠️ OpenAI 兼容自定义", callback_data="adm:provadd_custom:openai_compat"
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🛠️ Anthropic 原生自定义", callback_data="adm:provadd_custom:anthropic"
            ),
            InlineKeyboardButton(
                text="🛠️ Gemini 原生自定义", callback_data="adm:provadd_custom:gemini"
            ),
        ]
    )
    rows.append([InlineKeyboardButton(text="🔙 返回模型与供应商", callback_data="adm:llmhub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@admin_router.callback_query(F.data == "adm:provadd", SuperAdminFilter())
async def cb_provider_add_choose_preset(callback: CallbackQuery, state: FSMContext) -> None:
    """新增 LLM 供应商入口：展示厂商预设列表与自定义协议入口。"""
    await state.clear()
    text = (
        "🏢 <b>新增模型供应商</b>\n\n"
        "请选择常见厂商预设（自动预填接入协议与 API Base，仅需发送 API Key），"
        "或选择下方自定义协议手动填写完整地址："
    )
    await _edit_panel(callback, text, _build_provider_preset_picker_keyboard(), is_html=True)
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:provadd_tpl:"), SuperAdminFilter())
async def cb_provider_add_from_preset(callback: CallbackQuery, state: FSMContext) -> None:
    """选中 LLM 厂商预设后进入极简 Key 输入状态（支持可选自定义名称）。"""
    tpl_id = (callback.data or "").split(":", 2)[-1]
    tpl = get_llm_provider_template(tpl_id)
    if tpl is None:
        await callback.answer("预设模板不存在", show_alert=True)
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
    proto_label = LLM_PROTOCOL_LABELS.get(tpl.protocol, tpl.protocol)
    examples = " / ".join(f"<code>{html.escape(m)}</code>" for m in tpl.example_models[:3])
    example_line = f"\n- 常见模型：{examples}" if examples else ""
    hint_line = f"\n💡 {html.escape(tpl.hint)}" if tpl.hint else ""
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 返回预设列表", callback_data="adm:provadd")]]
    )
    await _edit_panel(
        callback,
        f"🏢 <b>快速新增供应商：{html.escape(tpl.name)}</b>\n\n"
        f"- 接入协议：<code>{html.escape(tpl.protocol)}</code>（{html.escape(proto_label)}）\n"
        f"- API Base：<code>{html.escape(tpl.api_base)}</code>{example_line}{hint_line}\n\n"
        "请直接发送 <b>API Key</b>（发后自动撤回，自动用预设名称建档）；\n"
        "如需自定义供应商名，可按 2 行发送：\n"
        "第 1 行：自定义名称\n"
        "第 2 行：API Key\n\n发送 /cancel 可取消。",
        kb,
        is_html=True,
    )
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:provadd_custom:"), SuperAdminFilter())
async def cb_provider_add_custom(callback: CallbackQuery, state: FSMContext) -> None:
    """选择自定义协议进入 3 行供应商输入状态。"""
    proto = (callback.data or "").split(":", 2)[-1]
    if proto not in SUPPORTED_LLM_PROTOCOLS:
        proto = DEFAULT_LLM_PROTOCOL
    proto_label = LLM_PROTOCOL_LABELS.get(proto, proto)
    label, hint = LLM_HUB_INPUT_FIELDS["add_provider"]
    await state.clear()
    await state.set_state(AdminPanelInputState.waiting_config_value)
    await state.update_data(
        config_scope="llm_hub",
        config_key="add_provider",
        custom_protocol=proto,
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 返回预设列表", callback_data="adm:provadd")]]
    )
    await _edit_panel(
        callback,
        f"🏢 <b>{html.escape(label)}（{html.escape(proto_label)}）</b>\n\n"
        f"{hint}\n\n发送 /cancel 可取消。",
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
    pid = _parse_cb_entity_id(callback.data)
    if pid is None:
        await callback.answer("参数错误", show_alert=True)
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
        await callback.answer("供应商不存在", show_alert=True)
        return
    async with session_factory() as session:
        fresh = await llm_repository.get_provider(session, pid)
        panel = (_render_provider_text(fresh), _build_provider_keyboard(fresh)) if fresh else None
    if panel:
        await _edit_panel(callback, *panel, is_html=True)
    await callback.answer(f"协议已切换为：{LLM_PROTOCOL_LABELS[next_proto]}")


def _render_remote_models_panel(
    provider_id: int,
    provider_name: str,
    remote_models: list[dict[str, str]],
    existing_keys: set[str],
    page: int,
    notice: str = "",
    quick_bind_model: tuple[int, str] | None = None,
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
                    text=f"🎯 设为全局默认主模型（{truncate_label(m_label, 18)}）",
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
    nav_row = _build_pagination_row(cur_page, total_pages, f"adm:provmodels:{provider_id}")
    if nav_row:
        rows.append(nav_row)
    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 重新拉取", callback_data=f"adm:provmodels_refresh:{provider_id}"
            ),
            InlineKeyboardButton(text="🔙 返回供应商", callback_data=f"adm:prov:{provider_id}"),
        ]
    )
    header = f"{notice}\n\n" if notice else ""
    text = (
        f"{header}📡 <b>{html.escape(provider_name)} — 远端模型列表</b>"
        f"（共 <code>{len(remote_models)}</code> 个，第 {cur_page + 1}/{total_pages} 页）\n\n"
        "点击任意模型即可一键导入（✅ 表示已注册，模型 ID 原样保存无需 <code>openai/</code> 前缀）："
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _load_or_fetch_remote_models(
    state: FSMContext,
    session_factory: SessionFactory,
    repo: LLMRepository,
    provider_id: int,
    *,
    force_refresh: bool = False,
) -> tuple[str, list[dict[str, str]], set[str]]:
    async with session_factory() as session:
        provider = await repo.get_provider(session, provider_id)
        if provider is None:
            raise LLMConfigValidationError("供应商不存在")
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

    api_key = decrypt_api_key(key_enc)
    fetched: list[RemoteModelInfo] = await fetch_provider_models(
        api_base=api_base, api_key=api_key, protocol=proto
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
    is_refresh = (callback.data or "").startswith("adm:provmodels_refresh:")
    pid = _parse_cb_entity_id(callback.data)
    page = 0 if is_refresh else max(0, _parse_cb_int(callback.data, 3) or 0)
    if pid is None:
        await callback.answer("参数错误", show_alert=True)
        return
    await callback.answer("📡 正在拉取模型列表…")
    try:
        prov_name, remote_models, existing_keys = await _load_or_fetch_remote_models(
            state, session_factory, llm_repository, pid, force_refresh=is_refresh
        )
    except (LLMConfigError, LLMConfigValidationError) as exc:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="➕ 手动新增模型", callback_data=f"adm:mdladd:{pid}")],
                [InlineKeyboardButton(text="🔙 返回供应商", callback_data=f"adm:prov:{pid}")],
            ]
        )
        await _edit_panel(
            callback,
            f"❌ {html.escape(str(exc))}\n\n部分聚合或中转站未开放 /models 接口，可直接点击下方手动新增模型。",
            kb,
            is_html=True,
        )
        return
    if not remote_models:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="➕ 手动新增模型", callback_data=f"adm:mdladd:{pid}")],
                [InlineKeyboardButton(text="🔙 返回供应商", callback_data=f"adm:prov:{pid}")],
            ]
        )
        await _edit_panel(callback, "⚠️ 上游接口未返回任何可用模型，请改用手动新增。", kb, is_html=True)
        return
    text, kb = _render_remote_models_panel(pid, prov_name, remote_models, existing_keys, page)
    await _edit_panel(callback, text, kb, is_html=True)


@admin_router.callback_query(F.data.startswith("adm:provmdlpick:"), SuperAdminFilter())
async def cb_provider_pick_remote_model(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: SessionFactory,
    llm_repository: LLMRepository = default_llm_repo,
) -> None:
    """点击远端模型条目快速导入至当前供应商（已存在则幂等跳过）。"""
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
        await callback.answer("模型列表缓存已失效，请重新拉取", show_alert=True)
        return

    picked = cached[idx]
    model_key = str(picked["id"] or "").strip()
    if not model_key or len(model_key) > 128:
        await callback.answer("模型 ID 为空或超过 128 字符限制，无法导入", show_alert=True)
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
        notice = f"✅ 已导入模型 <code>{html.escape(model_key)}</code>（可在供应商页点开调整多模态/思考与单价）。"
        toast = "导入成功"
    except IntegrityError:
        notice = f"ℹ️ 模型 <code>{html.escape(model_key)}</code> 已存在，跳过重复导入。"
        toast = "模型已存在"

    quick_bind_model: tuple[int, str] | None = None
    async with session_factory() as session:
        provider = await llm_repository.get_provider(session, pid)
        prov_name = provider.name if provider else "供应商"
        existing_keys = {m.model_key for m in (provider.models or [])} if provider else set()
        if created_id is not None:
            try:
                binding = await llm_repository.get_binding(session, GLOBAL_CONFIG_CHAT_ID)
                if binding is None or (
                    isinstance(binding, ChatLLMConfig) and binding.main_model_id is None
                ):
                    quick_bind_model = (created_id, display_name)
                    notice += "\n💡 检测到尚未绑定全局默认主模型，可点击下方按钮一键绑定。"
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
    )
    await _edit_panel(callback, text, kb, is_html=True)
    await callback.answer(toast)
