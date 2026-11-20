"""LLM 供应商、模型注册表与角色槽位绑定面板的文本与键盘渲染模块。"""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.db.models import ChatLLMConfig, LLMModel, LLMProvider
from src.services.billing import GLOBAL_CONFIG_CHAT_ID, format_limit_amount
from src.services.llm_config import LLMConfigError, decrypt_api_key, mask_api_key

from .utils import _build_pagination_row, _paginate_items

_MODEL_PICKER_PAGE_SIZE = 8


def _format_model_tag(model: LLMModel | None, default_text: str = "未配置") -> str:
    if model is None:
        return default_text
    prov_name = model.provider.name if getattr(model, "provider", None) else "未知供应商"
    return f"`{prov_name} / {model.display_name}` (`{model.model_key}`)"


def _render_llmhub_text(
    global_cfg: ChatLLMConfig | None, providers: list[LLMProvider]
) -> str:
    """渲染全局「🌐 模型与供应商管理」首页文本"""
    main_m = global_cfg.main_model if global_cfg else None
    scorer_m = global_cfg.scorer_model if global_cfg else None
    eff_scorer_m = scorer_m or main_m
    vision_m = global_cfg.vision_model if global_cfg else None
    main_eff = (global_cfg.main_reasoning_effort if global_cfg else None) or "关闭"
    scorer_eff = (global_cfg.scorer_reasoning_effort if global_cfg else None) or "关闭"
    total_models = sum(len(p.models or []) for p in providers)

    lines = [
        "🌐 **模型与供应商管理**\n",
        "📌 **全局默认角色绑定**：",
        f"- 主问答模型：{_format_model_tag(main_m)}",
        f"- 主模型思考档位：`{main_eff if (main_m and main_m.supports_reasoning) else '不支持/关闭'}`",
        f"- 意愿打分模型：{_format_model_tag(scorer_m, '跟随主模型')}",
        f"- 打分思考档位：`{scorer_eff if (eff_scorer_m and eff_scorer_m.supports_reasoning) else '不支持/关闭'}`",
        f"- 视觉转写模型：{_format_model_tag(vision_m, '自动(主模型直连或未配)')}\n",
        f"🏢 **已注册供应商**：`{len(providers)}` 个 ｜ **模型总数**：`{total_models}` 个",
    ]
    return "\n".join(lines)


def _build_llmhub_keyboard(
    global_cfg: ChatLLMConfig | None, providers: list[LLMProvider]
) -> InlineKeyboardMarkup:
    """构建全局「🌐 模型与供应商管理」首页内联键盘"""
    cid = GLOBAL_CONFIG_CHAT_ID
    rows = [
        [
            InlineKeyboardButton(
                text="🎯 全局主模型", callback_data=f"adm:llmslot:{cid}:main"
            ),
            InlineKeyboardButton(
                text="🧠 主模型思考档位", callback_data=f"adm:llmeff:{cid}:main"
            ),
        ],
        [
            InlineKeyboardButton(
                text="⚡ 全局打分模型", callback_data=f"adm:llmslot:{cid}:scorer"
            ),
            InlineKeyboardButton(
                text="🧠 打分思考档位", callback_data=f"adm:llmeff:{cid}:scorer"
            ),
        ],
        [
            InlineKeyboardButton(
                text="👁️ 全局视觉模型", callback_data=f"adm:llmslot:{cid}:vision"
            ),
        ],
    ]
    for p in providers:
        m_count = len(p.models or [])
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🏢 {p.name} ({m_count} 个模型)",
                    callback_data=f"adm:prov:{p.id}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text="➕ 新增供应商", callback_data="adm:provadd")]
    )
    rows.append(
        [InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_provider_text(provider: LLMProvider) -> str:
    """渲染单个供应商详情页文本"""
    try:
        key_mask = mask_api_key(decrypt_api_key(provider.api_key_enc))
    except LLMConfigError:
        key_mask = "⚠️ 解密失败（请重新设置）"
    models = provider.models or []
    lines = [
        f"🏢 **供应商：{provider.name}**\n",
        f"- **API Base**：`{provider.api_base}`",
        f"- **API Key**：`{key_mask}`",
        f"- **旗下模型数**：`{len(models)}` 个\n",
    ]
    if models:
        lines.append("📦 **模型列表**（点击下方模型按钮可配置能力与 Credits 单价）：")
        for m in models:
            v_tag = "👁️多模态" if m.supports_vision else "纯文本"
            r_tag = "🧠可思考" if m.supports_reasoning else "普通"
            lines.append(
                f"• **{m.display_name}** (`{m.model_key}`) [{v_tag} | {r_tag}]"
            )
    else:
        lines.append("📦 暂无模型，请点击下方「➕ 新增模型」添加。")
    return "\n".join(lines)


def _build_provider_keyboard(provider: LLMProvider) -> InlineKeyboardMarkup:
    """构建单个供应商详情页键盘"""
    pid = provider.id
    rows = []
    for m in provider.models or []:
        v_icon = "👁️" if m.supports_vision else "📝"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{v_icon} {m.display_name} ({m.model_key})",
                    callback_data=f"adm:mdl:{m.id}",
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text="➕ 新增模型", callback_data=f"adm:mdladd:{pid}"
                )
            ],
            [
                InlineKeyboardButton(
                    text="✏️ 修改名称",
                    callback_data=f"adm:provedit:{pid}:edit_provider_name",
                ),
                InlineKeyboardButton(
                    text="🌐 修改 Base",
                    callback_data=f"adm:provedit:{pid}:edit_provider_base",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔑 更换 API Key",
                    callback_data=f"adm:provedit:{pid}:edit_provider_key",
                ),
                InlineKeyboardButton(
                    text="🗑️ 删除供应商", callback_data=f"adm:provdel:{pid}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔙 返回模型与供应商", callback_data="adm:llmhub"
                )
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_model_text(model: LLMModel) -> str:
    """渲染单个模型详情与定价配置文本"""
    prov_name = model.provider.name if model.provider else "未知"
    v_str = "🟢 支持（可直连看图）" if model.supports_vision else "🔴 不支持"
    r_str = "🟢 支持（可选 low/medium/high）" if model.supports_reasoning else "🔴 不支持"
    in_p = format_limit_amount(model.input_price_per_m)
    cache_p = (
        format_limit_amount(model.cached_input_price_per_m)
        if model.cached_input_price_per_m is not None
        else f"同常规输入 ({in_p})"
    )
    out_p = format_limit_amount(model.output_price_per_m)
    return (
        f"🤖 **模型详情：{model.display_name}**\n\n"
        f"- **所属供应商**：`{prov_name}`\n"
        f"- **调用标识 (model_key)**：`{model.model_key}`\n"
        f"- **多模态看图**：{v_str}\n"
        f"- **思考档位调节**：{r_str}\n\n"
        "💰 **Token Credits 单价（每百万 Tokens）**：\n"
        f"- **常规输入价**：`{in_p}` Credits / 1M\n"
        f"- **缓存命中输入价**：`{cache_p}` Credits / 1M\n"
        f"- **输出单价**：`{out_p}` Credits / 1M"
    )


def _build_model_keyboard(model: LLMModel) -> InlineKeyboardMarkup:
    """构建单个模型配置与测试内联键盘"""
    mid = model.id
    v_btn = f"👁️ 多模态：{'🟢支持' if model.supports_vision else '🔴不支持'}"
    r_btn = f"🧠 思考档位：{'🟢支持' if model.supports_reasoning else '🔴不支持'}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=v_btn, callback_data=f"adm:mdltog:{mid}:vision"
                ),
                InlineKeyboardButton(
                    text=r_btn, callback_data=f"adm:mdltog:{mid}:reasoning"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💰 设置输入价",
                    callback_data=f"adm:mdledit:{mid}:edit_model_input_price",
                ),
                InlineKeyboardButton(
                    text="💰 设置缓存价",
                    callback_data=f"adm:mdledit:{mid}:edit_model_cache_price",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💰 设置输出价",
                    callback_data=f"adm:mdledit:{mid}:edit_model_output_price",
                ),
                InlineKeyboardButton(
                    text="✏️ 修改显示名",
                    callback_data=f"adm:mdledit:{mid}:edit_model_name",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔌 连通性测试", callback_data=f"adm:mdltest:{mid}"
                ),
                InlineKeyboardButton(
                    text="🗑️ 删除模型", callback_data=f"adm:mdldel:{mid}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔙 返回供应商",
                    callback_data=f"adm:prov:{model.provider_id}",
                )
            ],
        ]
    )


def _render_chat_llm_binding_text(
    chat_title: str,
    chat_id: int,
    chat_cfg: ChatLLMConfig | None,
    global_cfg: ChatLLMConfig | None,
) -> str:
    """渲染单群「🤖 LLM 配置」角色槽位绑定面板文本"""
    c_main = chat_cfg.main_model if chat_cfg else None
    g_main = global_cfg.main_model if global_cfg else None
    c_scorer = chat_cfg.scorer_model if chat_cfg else None
    g_scorer = global_cfg.scorer_model if global_cfg else None
    c_vision = chat_cfg.vision_model if chat_cfg else None
    g_vision = global_cfg.vision_model if global_cfg else None

    main_str = (
        f"🎯 本群指定 {_format_model_tag(c_main)}"
        if c_main
        else f"🌐 跟随全局 ({_format_model_tag(g_main, '未配置')})"
    )
    scorer_str = (
        f"🎯 本群指定 {_format_model_tag(c_scorer)}"
        if c_scorer
        else f"🌐 跟随全局 ({_format_model_tag(g_scorer, '跟随主模型')})"
    )
    vision_str = (
        f"🎯 本群指定 {_format_model_tag(c_vision)}"
        if c_vision
        else f"🌐 跟随全局 ({_format_model_tag(g_vision, '自动')})"
    )
    eff_main = (chat_cfg.main_reasoning_effort if chat_cfg else None) or "默认/关闭"
    eff_scorer = (chat_cfg.scorer_reasoning_effort if chat_cfg else None) or "默认/关闭"

    return (
        f"🤖 **按群 LLM 角色配置**\n"
        f"**{chat_title}** (`{chat_id}`)\n\n"
        f"- **主问答模型**：{main_str}\n"
        f"- **主模型思考档位**：`{eff_main}`\n"
        f"- **意愿打分模型**：{scorer_str}\n"
        f"- **打分思考档位**：`{eff_scorer}`\n"
        f"- **视觉转写模型**：{vision_str}\n\n"
        "💡 点击下方按钮可直接从已注册的模型池中点选切换。"
    )


def _build_chat_llm_binding_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    """构建单群「🤖 LLM 配置」角色槽位绑定面板内联键盘"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🤖 选择主模型", callback_data=f"adm:llmslot:{chat_id}:main"
                ),
                InlineKeyboardButton(
                    text="🧠 主模型思考档位", callback_data=f"adm:llmeff:{chat_id}:main"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⚡ 选择打分模型",
                    callback_data=f"adm:llmslot:{chat_id}:scorer",
                ),
                InlineKeyboardButton(
                    text="🧠 打分思考档位",
                    callback_data=f"adm:llmeff:{chat_id}:scorer",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="👁️ 选择视觉模型",
                    callback_data=f"adm:llmslot:{chat_id}:vision",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🧹 全部恢复跟随全局默认",
                    callback_data=f"adm:llmreset:{chat_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 返回群组设置", callback_data=f"adm:menu:{chat_id}"
                )
            ],
        ]
    )


def _build_slot_model_picker_keyboard(
    chat_id: int,
    slot: str,
    models: list[LLMModel],
    current_model_id: int | None,
    page: int = 0,
) -> InlineKeyboardMarkup:
    """构建某角色槽位的模型点选键盘（超过 8 个模型时自动分页）。"""
    page_models, cur_page, total_pages = _paginate_items(
        models, page, _MODEL_PICKER_PAGE_SIZE
    )
    rows = []
    for m in page_models:
        prov = m.provider.name if m.provider else "未知"
        check = "✅ " if m.id == current_model_id else ""
        v_icon = "👁️" if m.supports_vision else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{check}{prov} / {m.display_name} {v_icon}".strip(),
                    callback_data=f"adm:llmbind:{chat_id}:{slot}:{m.id}",
                )
            ]
        )
    nav_row = _build_pagination_row(
        cur_page, total_pages, f"adm:llmslot:{chat_id}:{slot}"
    )
    if nav_row:
        rows.append(nav_row)
    if chat_id != GLOBAL_CONFIG_CHAT_ID or slot != "main":
        clear_label = "🌐 跟随全局默认" if chat_id != GLOBAL_CONFIG_CHAT_ID else "🧹 清除绑定（跟随默认）"
        rows.append(
            [
                InlineKeyboardButton(
                    text=clear_label,
                    callback_data=f"adm:llmbind:{chat_id}:{slot}:0",
                )
            ]
        )
    back_cb = "adm:llmhub" if chat_id == GLOBAL_CONFIG_CHAT_ID else f"adm:llmmenu:{chat_id}"
    rows.append([InlineKeyboardButton(text="🔙 返回", callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
