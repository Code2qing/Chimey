"""全局配置中心面板文本渲染与内联键盘构建（消费 GLOBAL_CONFIG_SPECS 单一数据源）。"""

import html
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.db.session import get_db_embedding_dimensions
from src.i18n import LOCALE_EN, t
from src.services.global_config import GlobalConfigStore
from src.services.global_config_i18n import (
    get_category_description,
    get_category_parent_label,
    get_category_short_label,
    get_category_title,
    get_spec_hint,
    get_spec_label,
    get_spec_unit,
)
from src.services.global_config_schema import (
    GLOBAL_CONFIG_CATEGORIES,
    ConfigSpec,
    get_specs_by_category,
)
from src.services.llm_config import mask_api_key

from .utils import _grid_buttons

_LOCALIZED_CHOICE_KEYS: frozenset[str] = frozenset({"usage_footer_mode", "default_language"})


def _format_scalar_value(
    spec: ConfigSpec, value: Any, *, short: bool = False, locale: str | None = None
) -> str:
    """将配置项当前值格式化为适合面板正文或按钮展示的纯文本。"""
    if spec.is_secret:
        return mask_api_key(str(value) if value else None, locale=locale)
    if spec.value_type == "bool":
        return t("gcfg.val.bool_on", locale) if value else t("gcfg.val.bool_off", locale)
    if spec.value_type == "choice" and spec.key in _LOCALIZED_CHOICE_KEYS:
        choice_key = f"gcfg.choice.{spec.key}.{value}"
        rendered = t(choice_key, locale)
        if rendered != choice_key:
            return rendered
    if value is None or value == "":
        return (
            t("common.status.unset", locale)
            if spec.value_type != "optional_regex"
            else t("gcfg.val.builtin_default", locale)
        )
    if spec.value_type == "multiline_str":
        escaped = str(value).replace("\n", "\\n")
        limit = 12 if short else 42
        return escaped if len(escaped) <= limit else f"{escaped[:limit]}…"
    unit = get_spec_unit(spec, locale)
    text = f"{value}{unit}"
    limit = 16 if short else 48
    return text if len(text) <= limit else f"{text[:limit]}…"


def _build_spec_button(
    spec: ConfigSpec, value: Any, *, locale: str | None = None
) -> InlineKeyboardButton:
    """按值类型构造交互按钮（bool 一键切换、choice 一键循环、其他进输入态）。"""
    label = get_spec_label(spec, locale)
    short_val = _format_scalar_value(spec, value, short=True, locale=locale)
    sep = ": " if locale == LOCALE_EN else "："
    if spec.value_type == "bool":
        cb_prefix = "adm:gc:t"
    elif spec.value_type == "choice":
        cb_prefix = "adm:gc:y"
    else:
        cb_prefix = "adm:gc:e"
    return InlineKeyboardButton(text=f"{label}{sep}{short_val}", callback_data=f"{cb_prefix}:{spec.key}")


_GCFG_ROOT_LAYOUT: tuple[str, ...] = (
    "llm_hub",
    "retrieval",
    "tts_hub",
    "web_search",
    "proactive",
    "user_memory",
    "general",
    "pipeline",
)


def _iter_gcfg_root_entries(locale: str | None = None) -> list[tuple[str, str, str, str]]:
    """从 GLOBAL_CONFIG_CATEGORIES 单源组装全局配置中心首页的 7 个导航入口。"""
    entries: list[tuple[str, str, str, str]] = []
    for item in _GCFG_ROOT_LAYOUT:
        if item == "llm_hub":
            entries.append(
                (
                    t("gcfg.root.llm_title", locale),
                    t("gcfg.root.llm_short", locale),
                    t("gcfg.root.llm_desc", locale),
                    "adm:llmhub",
                )
            )
        elif item == "tts_hub":
            entries.append(
                (
                    t("gcfg.root.tts_title", locale),
                    t("gcfg.root.tts_short", locale),
                    t("gcfg.root.tts_desc", locale),
                    "adm:ttshub",
                )
            )
        else:
            meta = GLOBAL_CONFIG_CATEGORIES[item]
            entries.append(
                (
                    get_category_title(meta, locale),
                    get_category_short_label(meta, locale),
                    get_category_description(meta, locale),
                    f"adm:gc:c:{meta.key}",
                )
            )
    return entries


def _render_gcfg_root_text(store: GlobalConfigStore, *, locale: str | None = None) -> str:
    """渲染「⚙️ 全局配置」首页总览文本（受控 HTML）。"""
    overridden_cnt = len(store.overridden_keys)
    sep = ": " if locale == LOCALE_EN else "："
    lines = [
        t("gcfg.root.header", locale),
        t("gcfg.root.overridden", locale, count=overridden_cnt),
    ]
    for title, _label, desc, _cb in _iter_gcfg_root_entries(locale):
        lines.append(f"- <b>{html.escape(title)}</b>{sep}{html.escape(desc)}")
    lines.append(t("gcfg.root.footer", locale))
    return "\n".join(lines)


def _build_gcfg_root_keyboard(*, locale: str | None = None) -> InlineKeyboardMarkup:
    """构建「⚙️ 全局配置」首页两列导航键盘（7 个内聚模块 + 返回控制台）。"""
    entry_btns = [
        InlineKeyboardButton(text=short_label, callback_data=cb_data)
        for _title, short_label, _desc, cb_data in _iter_gcfg_root_entries(locale)
    ]
    rows = _grid_buttons(entry_btns, cols=2)
    rows.append([InlineKeyboardButton(text=t("adm.btn.back_root", locale), callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_gcfg_category_text(
    category: str,
    store: GlobalConfigStore,
    *,
    retrieval_stats: tuple[int, int] | None = None,
    locale: str | None = None,
) -> str:
    """渲染指定分类下的全部全局配置项明细（受控 HTML）。"""
    meta = GLOBAL_CONFIG_CATEGORIES[category]
    snap = store.get()
    specs = get_specs_by_category(category)
    sep = ": " if locale == LOCALE_EN else "："
    lines = [
        f"<b>{html.escape(get_category_title(meta, locale))}</b>\n"
        f"{html.escape(get_category_description(meta, locale))}\n"
    ]
    if category == "retrieval":
        db_dim = get_db_embedding_dimensions()
        lines.append(t("gcfg.ret.db_dim", locale, dim=db_dim))
        if retrieval_stats is not None:
            embedded_cnt, pending_cnt = retrieval_stats
            lines.append(
                t("gcfg.ret.progress", locale, embedded=embedded_cnt, pending=pending_cnt)
            )
    for spec in specs:
        val = getattr(snap, spec.key)
        disp = html.escape(_format_scalar_value(spec, val, short=False, locale=locale))
        tag = t("gcfg.tag.custom", locale) if store.is_overridden(spec.key) else ""
        lines.append(f"- <b>{html.escape(get_spec_label(spec, locale))}</b>{sep}<code>{disp}</code>{tag}")
    if category == "proactive":
        s1_on = (
            t("gcfg.pro.s1_on", locale)
            if snap.proactive_stage1_systemone_enabled
            else t("gcfg.pro.s1_off", locale)
        )
        lines.append(t("gcfg.pro.s1_line", locale, status=s1_on))
    lines.append(t("gcfg.cat.footer", locale))
    return "\n".join(lines)


def _build_gcfg_category_keyboard(
    category: str, store: GlobalConfigStore, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建指定分类下的参数操作键盘（两列排布）。"""
    meta = GLOBAL_CONFIG_CATEGORIES[category]
    snap = store.get()
    specs = get_specs_by_category(category)
    rows: list[list[InlineKeyboardButton]] = []
    if category == "retrieval":
        quick_enable_row: list[InlineKeyboardButton] = []
        if snap.embedding_model and snap.embedding_api_base and not snap.embedding_enabled:
            quick_enable_row.append(
                InlineKeyboardButton(
                    text=t("gcfg.btn.quick_enable_embed", locale),
                    callback_data="adm:gc:t:embedding_enabled",
                )
            )
        if snap.rerank_model and snap.rerank_api_base and not snap.rerank_enabled:
            quick_enable_row.append(
                InlineKeyboardButton(
                    text=t("gcfg.btn.quick_enable_rerank", locale),
                    callback_data="adm:gc:t:rerank_enabled",
                )
            )
        if quick_enable_row:
            rows.append(quick_enable_row)
        rows.extend(
            [
                [
                    InlineKeyboardButton(text=t("gcfg.btn.wiz_embed", locale), callback_data="adm:ret:wiz:embed"),
                    InlineKeyboardButton(text=t("gcfg.btn.test_embed", locale), callback_data="adm:ret:test:embed"),
                ],
                [
                    InlineKeyboardButton(text=t("gcfg.btn.wiz_rerank", locale), callback_data="adm:ret:wiz:rerank"),
                    InlineKeyboardButton(text=t("gcfg.btn.test_rerank", locale), callback_data="adm:ret:test:rerank"),
                ],
            ]
        )
    btns = [_build_spec_button(spec, getattr(snap, spec.key), locale=locale) for spec in specs]
    rows.extend(_grid_buttons(btns, cols=2))
    if category == "retrieval":
        rows.append(
            [InlineKeyboardButton(text=t("gcfg.btn.clear_vec", locale), callback_data="adm:ret:clearvec")]
        )
    if category == "proactive":
        s1_tag = "🟢" if snap.proactive_stage1_systemone_enabled else "🔴"
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("gcfg.btn.s1_entry", locale, tag=s1_tag),
                    callback_data="adm:gc:c:proactive_systemone",
                )
            ]
        )
    if meta.parent_callback:
        parent_label = get_category_parent_label(meta, locale)
        parent_text = (
            t("gcfg.btn.back_parent", locale, label=parent_label)
            if parent_label
            else t("common.btn.back", locale)
        )
        rows.append([InlineKeyboardButton(text=parent_text, callback_data=meta.parent_callback)])
    elif meta.parent_category:
        parent_meta = GLOBAL_CONFIG_CATEGORIES[meta.parent_category]
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("gcfg.btn.back_parent", locale, label=get_category_short_label(parent_meta, locale)),
                    callback_data=f"adm:gc:c:{meta.parent_category}",
                )
            ]
        )
    else:
        rows.append([InlineKeyboardButton(text=t("gcfg.btn.back_gcfg", locale), callback_data="adm:gcfg")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_gcfg_edit_text(
    spec: ConfigSpec, store: GlobalConfigStore, *, locale: str | None = None
) -> str:
    """渲染单项编辑输入提示文案（受控 HTML）。"""
    snap = store.get()
    cur_disp = html.escape(_format_scalar_value(spec, getattr(snap, spec.key), short=False, locale=locale))
    default_disp = (
        t("common.status.unset", locale)
        if spec.is_secret
        else html.escape(_format_scalar_value(spec, spec.default, short=False, locale=locale))
    )
    return t(
        "gcfg.edit.body",
        locale,
        label=html.escape(get_spec_label(spec, locale)),
        current=cur_disp,
        default=default_disp,
        hint=get_spec_hint(spec, locale),
    )


def _build_gcfg_edit_keyboard(
    spec: ConfigSpec, store: GlobalConfigStore, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建单项编辑键盘（自定义过时提供一键恢复默认）。"""
    rows: list[list[InlineKeyboardButton]] = []
    if store.is_overridden(spec.key):
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("gcfg.btn.reset_default", locale),
                    callback_data=f"adm:gc:r:{spec.key}",
                )
            ]
        )
    meta = GLOBAL_CONFIG_CATEGORIES.get(spec.category)
    if meta and meta.host_direct and meta.parent_callback:
        parent_label = get_category_parent_label(meta, locale)
        back_text = (
            t("gcfg.btn.back_parent", locale, label=parent_label)
            if parent_label
            else t("common.btn.back", locale)
        )
        back_cb = meta.parent_callback
    else:
        back_text = t("gcfg.btn.back_cat", locale)
        back_cb = f"adm:gc:c:{spec.category}"
    rows.append([InlineKeyboardButton(text=back_text, callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
