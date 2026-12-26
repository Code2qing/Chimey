"""LLM 供应商、模型注册表与角色槽位绑定面板的文本与键盘渲染模块。"""

import html

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.db.models import ChatLLMConfig, LLMModel, LLMProvider
from src.i18n import LOCALE_EN, t
from src.services.billing import GLOBAL_CONFIG_CHAT_ID, format_limit_amount
from src.services.global_config import get_global_config
from src.services.llm import DEFAULT_LLM_PROTOCOL, get_llm_protocol_label
from src.services.llm_config import LLMConfigError, decrypt_api_key, mask_api_key

from .utils import _build_pagination_row, _paginate_items

_MODEL_PICKER_PAGE_SIZE = 8


def _format_model_tag(
    model: LLMModel | None, default_text: str | None = None, *, locale: str | None = None
) -> str:
    if model is None:
        return html.escape(default_text if default_text is not None else t("adm.llm.unconfigured", locale))
    prov_name = (
        html.escape(model.provider.name)
        if getattr(model, "provider", None)
        else t("adm.llm.unknown_provider", locale)
    )
    disp = html.escape(model.display_name or "")
    key = html.escape(model.model_key or "")
    return f"<code>{prov_name} / {disp}</code> (<code>{key}</code>)"


def _render_llmhub_text(
    global_cfg: ChatLLMConfig | None,
    providers: list[LLMProvider],
    *,
    llm_timeout: float | None = None,
    locale: str | None = None,
) -> str:
    """渲染全局「🌐 模型与供应商管理」首页文本（受控 HTML）。"""
    main_m = global_cfg.main_model if global_cfg else None
    scorer_m = global_cfg.scorer_model if global_cfg else None
    eff_scorer_m = scorer_m or main_m
    vision_m = global_cfg.vision_model if global_cfg else None
    memory_m = getattr(global_cfg, "memory_model", None) if global_cfg else None
    off_str = t("common.status.off", locale)
    main_eff = (global_cfg.main_reasoning_effort if global_cfg else None) or off_str
    scorer_eff = (global_cfg.scorer_reasoning_effort if global_cfg else None) or off_str
    total_models = sum(len(p.models or []) for p in providers)
    gcfg = get_global_config()
    llm_timeout_val = gcfg.llm_timeout if llm_timeout is None else llm_timeout
    unsupported = t("adm.llm.unsupported_off", locale)

    base_text = t(
        "adm.llm.hub.body",
        locale,
        main_m=_format_model_tag(main_m, locale=locale),
        main_eff=html.escape(main_eff) if (main_m and main_m.supports_reasoning) else unsupported,
        scorer_m=_format_model_tag(scorer_m, t("adm.llm.follow_main", locale), locale=locale),
        scorer_eff=(
            html.escape(scorer_eff)
            if (eff_scorer_m and eff_scorer_m.supports_reasoning)
            else unsupported
        ),
        timeout=f"{llm_timeout_val:g}",
        vision_m=_format_model_tag(vision_m, t("adm.llm.auto_vision", locale), locale=locale),
        v_dim=gcfg.vision_max_dimension,
        v_q=gcfg.vision_jpeg_quality,
        v_to=f"{gcfg.vision_timeout:g}",
        prov_cnt=len(providers),
        model_cnt=total_models,
    )
    mem_tag = _format_model_tag(memory_m, t("adm.llm.follow_scorer", locale), locale=locale)
    sep = ": " if locale == LOCALE_EN else "："
    return f"{base_text}\n- {html.escape(t('adm.llm.slot.memory', locale))}{sep}{mem_tag}"


def _build_llmhub_keyboard(
    global_cfg: ChatLLMConfig | None,
    providers: list[LLMProvider],
    *,
    llm_timeout: float | None = None,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """构建全局「🌐 模型与供应商管理」首页内联键盘"""
    cid = GLOBAL_CONFIG_CHAT_ID
    llm_timeout_val = get_global_config().llm_timeout if llm_timeout is None else llm_timeout
    rows = [
        [
            InlineKeyboardButton(text=t("adm.llm.btn.global_main", locale), callback_data=f"adm:llmslot:{cid}:main"),
            InlineKeyboardButton(text=t("adm.llm.btn.main_eff", locale), callback_data=f"adm:llmeff:{cid}:main"),
        ],
        [
            InlineKeyboardButton(text=t("adm.llm.btn.global_scorer", locale), callback_data=f"adm:llmslot:{cid}:scorer"),
            InlineKeyboardButton(text=t("adm.llm.btn.scorer_eff", locale), callback_data=f"adm:llmeff:{cid}:scorer"),
        ],
        [
            InlineKeyboardButton(text=t("adm.llm.btn.global_vision", locale), callback_data=f"adm:llmslot:{cid}:vision"),
            InlineKeyboardButton(text=t("adm.llm.btn.vision_cfg", locale), callback_data="adm:gc:c:vision"),
        ],
        [
            InlineKeyboardButton(text=t("adm.llm.btn.global_memory", locale), callback_data=f"adm:llmslot:{cid}:memory"),
            InlineKeyboardButton(
                text=t("adm.llm.btn.timeout", locale, timeout=f"{llm_timeout_val:g}"),
                callback_data="adm:gc:e:llm_timeout",
            ),
        ],
    ]
    for p in providers:
        m_count = len(p.models or [])
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("adm.llm.btn.prov_item", locale, name=p.name, count=m_count),
                    callback_data=f"adm:prov:{p.id}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=t("adm.llm.btn.add_prov", locale), callback_data="adm:provadd")])
    rows.append([InlineKeyboardButton(text=t("gcfg.btn.back_gcfg", locale), callback_data="adm:gcfg")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_provider_text(provider: LLMProvider, *, locale: str | None = None) -> str:
    """渲染单个供应商详情页文本（受控 HTML，动态字段严格转义）。"""
    try:
        key_mask = mask_api_key(decrypt_api_key(provider.api_key_enc, locale=locale), locale=locale)
    except LLMConfigError:
        key_mask = t("adm.llm.prov.key_decrypt_fail", locale)
    models = provider.models or []
    proto = getattr(provider, "protocol", DEFAULT_LLM_PROTOCOL) or DEFAULT_LLM_PROTOCOL
    proto_label = get_llm_protocol_label(proto, locale)
    lines = [
        t(
            "adm.llm.prov.header",
            locale,
            name=html.escape(provider.name or ""),
            proto=html.escape(proto),
            proto_label=html.escape(proto_label),
            api_base=html.escape(provider.api_base or ""),
            key_mask=html.escape(key_mask),
            count=len(models),
        )
    ]
    if models:
        lines.append(t("adm.llm.prov.models_title", locale))
        for m in models:
            v_tag = t("adm.llm.tag.vision", locale) if m.supports_vision else t("adm.llm.tag.text_only", locale)
            r_tag = t("adm.llm.tag.reasoning", locale) if m.supports_reasoning else t("adm.llm.tag.normal", locale)
            lines.append(
                f"• <b>{html.escape(m.display_name or '')}</b> "
                f"(<code>{html.escape(m.model_key or '')}</code>) [{v_tag} | {r_tag}]"
            )
    else:
        lines.append(t("adm.llm.prov.models_empty", locale))
    return "\n".join(lines)


def _build_provider_keyboard(
    provider: LLMProvider, *, locale: str | None = None
) -> InlineKeyboardMarkup:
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
                InlineKeyboardButton(text=t("adm.llm.btn.fetch_models", locale), callback_data=f"adm:provmodels:{pid}:0"),
                InlineKeyboardButton(text=t("adm.llm.btn.manual_add_model", locale), callback_data=f"adm:mdladd:{pid}"),
            ],
            [
                InlineKeyboardButton(text=t("adm.llm.btn.cycle_proto", locale), callback_data=f"adm:provproto:{pid}"),
                InlineKeyboardButton(text=t("adm.llm.btn.edit_name", locale), callback_data=f"adm:provedit:{pid}:edit_provider_name"),
            ],
            [
                InlineKeyboardButton(text=t("adm.llm.btn.edit_base", locale), callback_data=f"adm:provedit:{pid}:edit_provider_base"),
                InlineKeyboardButton(text=t("adm.llm.btn.edit_key", locale), callback_data=f"adm:provedit:{pid}:edit_provider_key"),
            ],
            [
                InlineKeyboardButton(text=t("adm.llm.btn.del_prov", locale), callback_data=f"adm:provdel:{pid}"),
                InlineKeyboardButton(text=t("adm.llm.btn.back_hub", locale), callback_data="adm:llmhub"),
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_model_text(model: LLMModel, *, locale: str | None = None) -> str:
    """渲染单个模型详情与定价配置文本（受控 HTML，动态字段严格转义）。"""
    prov_name = html.escape(model.provider.name) if model.provider else t("adm.llm.unknown", locale)
    v_str = t("adm.llm.model.vision_on", locale) if model.supports_vision else t("adm.llm.model.vision_off", locale)
    r_str = t("adm.llm.model.reason_on", locale) if model.supports_reasoning else t("adm.llm.model.reason_off", locale)
    in_p = format_limit_amount(model.input_price_per_m)
    cache_p = (
        format_limit_amount(model.cached_input_price_per_m)
        if model.cached_input_price_per_m is not None
        else t("adm.llm.model.same_as_input", locale, price=in_p)
    )
    out_p = format_limit_amount(model.output_price_per_m)
    return t(
        "adm.llm.model.detail",
        locale,
        name=html.escape(model.display_name or ""),
        prov=prov_name,
        key=html.escape(model.model_key or ""),
        vision=v_str,
        reasoning=r_str,
        in_p=in_p,
        cache_p=cache_p,
        out_p=out_p,
    )


def _build_model_keyboard(
    model: LLMModel, *, show_set_global_main: bool = False, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建单个模型配置与测试内联键盘"""
    mid = model.id
    v_btn = t(
        "adm.llm.btn.toggle_vision",
        locale,
        state=t("adm.llm.state.supported", locale) if model.supports_vision else t("adm.llm.state.unsupported", locale),
    )
    r_btn = t(
        "adm.llm.btn.toggle_reason",
        locale,
        state=t("adm.llm.state.supported", locale) if model.supports_reasoning else t("adm.llm.state.unsupported", locale),
    )
    rows: list[list[InlineKeyboardButton]] = []
    if show_set_global_main:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("adm.llm.btn.set_global_main", locale),
                    callback_data=f"adm:llmbind:{GLOBAL_CONFIG_CHAT_ID}:main:{mid}",
                )
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(text=v_btn, callback_data=f"adm:mdltog:{mid}:vision"),
                InlineKeyboardButton(text=r_btn, callback_data=f"adm:mdltog:{mid}:reasoning"),
            ],
            [
                InlineKeyboardButton(text=t("adm.llm.btn.set_in_price", locale), callback_data=f"adm:mdledit:{mid}:edit_model_input_price"),
                InlineKeyboardButton(text=t("adm.llm.btn.set_cache_price", locale), callback_data=f"adm:mdledit:{mid}:edit_model_cache_price"),
            ],
            [
                InlineKeyboardButton(text=t("adm.llm.btn.set_out_price", locale), callback_data=f"adm:mdledit:{mid}:edit_model_output_price"),
                InlineKeyboardButton(text=t("adm.llm.btn.edit_disp_name", locale), callback_data=f"adm:mdledit:{mid}:edit_model_name"),
            ],
            [
                InlineKeyboardButton(text=t("adm.llm.btn.edit_model_key", locale), callback_data=f"adm:mdledit:{mid}:edit_model_key"),
                InlineKeyboardButton(text=t("adm.llm.btn.test_conn", locale), callback_data=f"adm:mdltest:{mid}"),
            ],
            [
                InlineKeyboardButton(text=t("adm.llm.btn.del_model", locale), callback_data=f"adm:mdldel:{mid}"),
                InlineKeyboardButton(text=t("adm.llm.btn.back_prov", locale), callback_data=f"adm:prov:{model.provider_id}"),
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_chat_llm_binding_text(
    chat_title: str,
    chat_id: int,
    chat_cfg: ChatLLMConfig | None,
    global_cfg: ChatLLMConfig | None,
    *,
    locale: str | None = None,
) -> str:
    """渲染单群「🤖 LLM 配置」角色槽位绑定面板文本（受控 HTML）。"""
    c_main = chat_cfg.main_model if chat_cfg else None
    g_main = global_cfg.main_model if global_cfg else None
    c_scorer = chat_cfg.scorer_model if chat_cfg else None
    g_scorer = global_cfg.scorer_model if global_cfg else None
    c_vision = chat_cfg.vision_model if chat_cfg else None
    g_vision = global_cfg.vision_model if global_cfg else None
    c_memory = getattr(chat_cfg, "memory_model", None) if chat_cfg else None
    g_memory = getattr(global_cfg, "memory_model", None) if global_cfg else None

    main_str = (
        t("adm.llm.chat.custom_prefix", locale, tag=_format_model_tag(c_main, locale=locale))
        if c_main
        else t("adm.llm.chat.global_prefix", locale, tag=_format_model_tag(g_main, locale=locale))
    )
    scorer_str = (
        t("adm.llm.chat.custom_prefix", locale, tag=_format_model_tag(c_scorer, locale=locale))
        if c_scorer
        else t(
            "adm.llm.chat.global_prefix",
            locale,
            tag=_format_model_tag(g_scorer, t("adm.llm.follow_main", locale), locale=locale),
        )
    )
    vision_str = (
        t("adm.llm.chat.custom_prefix", locale, tag=_format_model_tag(c_vision, locale=locale))
        if c_vision
        else t(
            "adm.llm.chat.global_prefix",
            locale,
            tag=_format_model_tag(g_vision, t("adm.llm.auto_short", locale), locale=locale),
        )
    )
    default_off = t("adm.llm.default_off", locale)
    eff_main = html.escape((chat_cfg.main_reasoning_effort if chat_cfg else None) or default_off)
    eff_scorer = html.escape((chat_cfg.scorer_reasoning_effort if chat_cfg else None) or default_off)

    base_body = t(
        "adm.llm.chat.body",
        locale,
        title=html.escape(chat_title or t("common.unknown_group", locale)),
        chat_id=chat_id,
        main=main_str,
        eff_main=eff_main,
        scorer=scorer_str,
        eff_scorer=eff_scorer,
        vision=vision_str,
    )
    memory_str = (
        t("adm.llm.chat.custom_prefix", locale, tag=_format_model_tag(c_memory, locale=locale))
        if c_memory
        else t(
            "adm.llm.chat.global_prefix",
            locale,
            tag=_format_model_tag(g_memory, t("adm.llm.follow_scorer", locale), locale=locale),
        )
    )
    sep = ": " if locale == LOCALE_EN else "："
    return f"{base_body}\n- <b>{html.escape(t('adm.llm.slot.memory', locale))}</b>{sep}{memory_str}"


def _build_chat_llm_binding_keyboard(
    chat_id: int, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建单群「🤖 LLM 配置」角色槽位绑定面板内联键盘"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=t("adm.llm.chat.btn.pick_main", locale), callback_data=f"adm:llmslot:{chat_id}:main"),
                InlineKeyboardButton(text=t("adm.llm.btn.main_eff", locale), callback_data=f"adm:llmeff:{chat_id}:main"),
            ],
            [
                InlineKeyboardButton(text=t("adm.llm.chat.btn.pick_scorer", locale), callback_data=f"adm:llmslot:{chat_id}:scorer"),
                InlineKeyboardButton(text=t("adm.llm.btn.scorer_eff", locale), callback_data=f"adm:llmeff:{chat_id}:scorer"),
            ],
            [
                InlineKeyboardButton(text=t("adm.llm.chat.btn.pick_vision", locale), callback_data=f"adm:llmslot:{chat_id}:vision"),
                InlineKeyboardButton(text=t("adm.llm.chat.btn.pick_memory", locale), callback_data=f"adm:llmslot:{chat_id}:memory"),
            ],
            [
                InlineKeyboardButton(text=t("adm.llm.chat.btn.reset_all", locale), callback_data=f"adm:llmreset:{chat_id}"),
            ],
            [
                InlineKeyboardButton(text=t("adm.btn.back_chat", locale), callback_data=f"adm:menu:{chat_id}"),
            ],
        ]
    )


def _build_slot_model_picker_keyboard(
    chat_id: int,
    slot: str,
    models: list[LLMModel],
    current_model_id: int | None,
    page: int = 0,
    *,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """构建某角色槽位的模型点选键盘（超过 8 个模型时自动分页）。"""
    page_models, cur_page, total_pages = _paginate_items(
        models, page, _MODEL_PICKER_PAGE_SIZE
    )
    rows = []
    for m in page_models:
        prov = m.provider.name if m.provider else t("adm.llm.unknown", locale)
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
        cur_page, total_pages, f"adm:llmslot:{chat_id}:{slot}", locale=locale
    )
    if nav_row:
        rows.append(nav_row)
    if chat_id != GLOBAL_CONFIG_CHAT_ID or slot != "main":
        clear_label = (
            t("adm.llm.picker.follow_global", locale)
            if chat_id != GLOBAL_CONFIG_CHAT_ID
            else t("adm.llm.picker.clear_binding", locale)
        )
        rows.append(
            [InlineKeyboardButton(text=clear_label, callback_data=f"adm:llmbind:{chat_id}:{slot}:0")]
        )
    back_cb = "adm:llmhub" if chat_id == GLOBAL_CONFIG_CHAT_ID else f"adm:llmmenu:{chat_id}"
    rows.append([InlineKeyboardButton(text=t("common.btn.back", locale), callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
