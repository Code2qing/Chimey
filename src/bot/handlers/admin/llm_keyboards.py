"""LLM 供应商、模型注册表与角色槽位绑定面板的文本与键盘渲染模块。"""

import html

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.db.models import ChatLLMConfig, LLMModel, LLMProvider
from src.services.billing import GLOBAL_CONFIG_CHAT_ID, format_limit_amount
from src.services.global_config import get_global_config
from src.services.llm import DEFAULT_LLM_PROTOCOL, LLM_PROTOCOL_LABELS
from src.services.llm_config import LLMConfigError, decrypt_api_key, mask_api_key

from .utils import _build_pagination_row, _paginate_items

_MODEL_PICKER_PAGE_SIZE = 8


def _format_model_tag(model: LLMModel | None, default_text: str = "未配置") -> str:
    if model is None:
        return html.escape(default_text)
    prov_name = (
        html.escape(model.provider.name) if getattr(model, "provider", None) else "未知供应商"
    )
    disp = html.escape(model.display_name or "")
    key = html.escape(model.model_key or "")
    return f"<code>{prov_name} / {disp}</code> (<code>{key}</code>)"


def _render_llmhub_text(
    global_cfg: ChatLLMConfig | None,
    providers: list[LLMProvider],
    *,
    llm_timeout: float | None = None,
) -> str:
    """渲染全局「🌐 模型与供应商管理」首页文本（受控 HTML）。"""
    main_m = global_cfg.main_model if global_cfg else None
    scorer_m = global_cfg.scorer_model if global_cfg else None
    eff_scorer_m = scorer_m or main_m
    vision_m = global_cfg.vision_model if global_cfg else None
    main_eff = (global_cfg.main_reasoning_effort if global_cfg else None) or "关闭"
    scorer_eff = (global_cfg.scorer_reasoning_effort if global_cfg else None) or "关闭"
    total_models = sum(len(p.models or []) for p in providers)
    gcfg = get_global_config()
    llm_timeout_val = gcfg.llm_timeout if llm_timeout is None else llm_timeout

    lines = [
        "🌐 <b>模型与供应商管理</b>\n",
        "📌 <b>全局默认角色绑定</b>：",
        f"- 主问答模型：{_format_model_tag(main_m)}",
        f"- 主模型思考档位：<code>{html.escape(main_eff) if (main_m and main_m.supports_reasoning) else '不支持/关闭'}</code>",
        f"- 插话判断模型：{_format_model_tag(scorer_m, '跟随主模型')}",
        f"- 判断思考档位：<code>{html.escape(scorer_eff) if (eff_scorer_m and eff_scorer_m.supports_reasoning) else '不支持/关闭'}</code>",
        f"- 对话调用超时：<code>{llm_timeout_val:g}s</code>",
        f"- 看图模型：{_format_model_tag(vision_m, '自动(主模型支持看图时直连)')}",
        f"- 看图缩放参数：边长 <code>{gcfg.vision_max_dimension}px</code> ｜ JPEG <code>{gcfg.vision_jpeg_quality}</code> ｜ 超时 <code>{gcfg.vision_timeout:g}s</code>\n",
        f"🏢 <b>已注册供应商</b>：<code>{len(providers)}</code> 个 ｜ <b>模型总数</b>：<code>{total_models}</code> 个",
    ]
    return "\n".join(lines)


def _build_llmhub_keyboard(
    global_cfg: ChatLLMConfig | None,
    providers: list[LLMProvider],
    *,
    llm_timeout: float | None = None,
) -> InlineKeyboardMarkup:
    """构建全局「🌐 模型与供应商管理」首页内联键盘"""
    cid = GLOBAL_CONFIG_CHAT_ID
    llm_timeout_val = get_global_config().llm_timeout if llm_timeout is None else llm_timeout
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
                text="⚡ 全局插话判断模型", callback_data=f"adm:llmslot:{cid}:scorer"
            ),
            InlineKeyboardButton(
                text="🧠 判断思考档位", callback_data=f"adm:llmeff:{cid}:scorer"
            ),
        ],
        [
            InlineKeyboardButton(
                text="👁️ 全局看图模型", callback_data=f"adm:llmslot:{cid}:vision"
            ),
            InlineKeyboardButton(
                text="🖼️ 看图参数", callback_data="adm:gc:c:vision"
            ),
        ],
        [
            InlineKeyboardButton(
                text=f"⏱️ 对话超时：{llm_timeout_val:g}s",
                callback_data="adm:gc:e:llm_timeout",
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
        [InlineKeyboardButton(text="🔙 返回全局配置", callback_data="adm:gcfg")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_provider_text(provider: LLMProvider) -> str:
    """渲染单个供应商详情页文本（受控 HTML，动态字段严格转义）。"""
    try:
        key_mask = mask_api_key(decrypt_api_key(provider.api_key_enc))
    except LLMConfigError:
        key_mask = "⚠️ 解密失败（请重新设置）"
    models = provider.models or []
    proto = getattr(provider, "protocol", DEFAULT_LLM_PROTOCOL) or DEFAULT_LLM_PROTOCOL
    proto_label = LLM_PROTOCOL_LABELS.get(proto, proto)
    lines = [
        f"🏢 <b>供应商：{html.escape(provider.name or '')}</b>\n",
        f"- <b>接入协议</b>：<code>{html.escape(proto)}</code>（{html.escape(proto_label)}）",
        f"- <b>API Base</b>：<code>{html.escape(provider.api_base or '')}</code>",
        f"- <b>API Key</b>：<code>{html.escape(key_mask)}</code>",
        f"- <b>旗下模型数</b>：<code>{len(models)}</code> 个\n",
    ]
    if models:
        lines.append("📦 <b>模型列表</b>（点击下方模型按钮可配置能力与 Credits 单价）：")
        for m in models:
            v_tag = "👁️多模态" if m.supports_vision else "纯文本"
            r_tag = "🧠可思考" if m.supports_reasoning else "普通"
            lines.append(
                f"• <b>{html.escape(m.display_name or '')}</b> "
                f"(<code>{html.escape(m.model_key or '')}</code>) [{v_tag} | {r_tag}]"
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
                    text="📡 拉取模型列表", callback_data=f"adm:provmodels:{pid}:0"
                ),
                InlineKeyboardButton(
                    text="➕ 手动新增模型", callback_data=f"adm:mdladd:{pid}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔄 切换协议",
                    callback_data=f"adm:provproto:{pid}",
                ),
                InlineKeyboardButton(
                    text="✏️ 修改名称",
                    callback_data=f"adm:provedit:{pid}:edit_provider_name",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🌐 修改 Base",
                    callback_data=f"adm:provedit:{pid}:edit_provider_base",
                ),
                InlineKeyboardButton(
                    text="🔑 更换 API Key",
                    callback_data=f"adm:provedit:{pid}:edit_provider_key",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗑️ 删除供应商", callback_data=f"adm:provdel:{pid}"
                ),
                InlineKeyboardButton(
                    text="🔙 返回模型与供应商", callback_data="adm:llmhub"
                ),
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_model_text(model: LLMModel) -> str:
    """渲染单个模型详情与定价配置文本（受控 HTML，动态字段严格转义）。"""
    prov_name = html.escape(model.provider.name) if model.provider else "未知"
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
        f"🤖 <b>模型详情：{html.escape(model.display_name or '')}</b>\n\n"
        f"- <b>所属供应商</b>：<code>{prov_name}</code>\n"
        f"- <b>模型 ID</b>：<code>{html.escape(model.model_key or '')}</code>\n"
        f"- <b>多模态看图</b>：{v_str}\n"
        f"- <b>思考档位调节</b>：{r_str}\n\n"
        "💰 <b>Token Credits 单价（每百万 Tokens）</b>：\n"
        f"- <b>常规输入价</b>：<code>{in_p}</code> Credits / 1M\n"
        f"- <b>缓存命中输入价</b>：<code>{cache_p}</code> Credits / 1M\n"
        f"- <b>输出单价</b>：<code>{out_p}</code> Credits / 1M"
    )


def _build_model_keyboard(
    model: LLMModel, *, show_set_global_main: bool = False
) -> InlineKeyboardMarkup:
    """构建单个模型配置与测试内联键盘"""
    mid = model.id
    v_btn = f"👁️ 多模态：{'🟢支持' if model.supports_vision else '🔴不支持'}"
    r_btn = f"🧠 思考档位：{'🟢支持' if model.supports_reasoning else '🔴不支持'}"
    rows: list[list[InlineKeyboardButton]] = []
    if show_set_global_main:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🎯 设为全局默认主模型",
                    callback_data=f"adm:llmbind:{GLOBAL_CONFIG_CHAT_ID}:main:{mid}",
                )
            ]
        )
    rows.extend(
        [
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
                    text="🔧 修改模型 ID",
                    callback_data=f"adm:mdledit:{mid}:edit_model_key",
                ),
                InlineKeyboardButton(
                    text="🔌 连通性测试", callback_data=f"adm:mdltest:{mid}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗑️ 删除模型", callback_data=f"adm:mdldel:{mid}"
                ),
                InlineKeyboardButton(
                    text="🔙 返回供应商",
                    callback_data=f"adm:prov:{model.provider_id}",
                ),
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_chat_llm_binding_text(
    chat_title: str,
    chat_id: int,
    chat_cfg: ChatLLMConfig | None,
    global_cfg: ChatLLMConfig | None,
) -> str:
    """渲染单群「🤖 LLM 配置」角色槽位绑定面板文本（受控 HTML）。"""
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
    eff_main = html.escape((chat_cfg.main_reasoning_effort if chat_cfg else None) or "默认/关闭")
    eff_scorer = html.escape((chat_cfg.scorer_reasoning_effort if chat_cfg else None) or "默认/关闭")

    return (
        "🤖 <b>按群 LLM 角色配置</b>\n"
        f"<b>{html.escape(chat_title or '未知群组')}</b> (<code>{chat_id}</code>)\n\n"
        f"- <b>主问答模型</b>：{main_str}\n"
        f"- <b>主模型思考档位</b>：<code>{eff_main}</code>\n"
        f"- <b>插话判断模型</b>：{scorer_str}\n"
        f"- <b>判断思考档位</b>：<code>{eff_scorer}</code>\n"
        f"- <b>看图模型</b>：{vision_str}\n\n"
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
                    text="⚡ 选择插话判断模型",
                    callback_data=f"adm:llmslot:{chat_id}:scorer",
                ),
                InlineKeyboardButton(
                    text="🧠 判断思考档位",
                    callback_data=f"adm:llmeff:{chat_id}:scorer",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="👁️ 选择看图模型",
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
