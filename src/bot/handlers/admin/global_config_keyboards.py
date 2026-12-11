"""全局配置中心面板文本渲染与内联键盘构建（消费 GLOBAL_CONFIG_SPECS 单一数据源）。"""

import html
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.services.global_config import GlobalConfigStore
from src.services.global_config_schema import (
    GLOBAL_CONFIG_CATEGORIES,
    TOP_LEVEL_CATEGORY_KEYS,
    ConfigSpec,
    get_specs_by_category,
)
from src.services.llm_config import mask_api_key

from .utils import _grid_buttons


def _format_scalar_value(spec: ConfigSpec, value: Any, *, short: bool = False) -> str:
    """将配置项当前值格式化为适合面板正文或按钮展示的纯文本。"""
    if spec.is_secret:
        return mask_api_key(str(value) if value else None)
    if spec.value_type == "bool":
        return "🟢 开启" if value else "🔴 关闭"
    if value is None or value == "":
        return "未设置" if spec.value_type != "optional_regex" else "内置默认"
    if spec.value_type == "multiline_str":
        escaped = str(value).replace("\n", "\\n")
        limit = 12 if short else 42
        return escaped if len(escaped) <= limit else f"{escaped[:limit]}…"
    text = f"{value}{spec.unit}"
    limit = 16 if short else 48
    return text if len(text) <= limit else f"{text[:limit]}…"


def _build_spec_button(spec: ConfigSpec, value: Any) -> InlineKeyboardButton:
    """按值类型构造交互按钮（bool 一键切换、choice 一键循环、其他进输入态）。"""
    short_val = _format_scalar_value(spec, value, short=True)
    if spec.value_type == "bool":
        return InlineKeyboardButton(
            text=f"{spec.label}：{short_val}",
            callback_data=f"adm:gc:t:{spec.key}",
        )
    if spec.value_type == "choice":
        return InlineKeyboardButton(
            text=f"{spec.label}：{short_val}",
            callback_data=f"adm:gc:y:{spec.key}",
        )
    return InlineKeyboardButton(
        text=f"{spec.label}：{short_val}",
        callback_data=f"adm:gc:e:{spec.key}",
    )


def _render_gcfg_root_text(store: GlobalConfigStore) -> str:
    """渲染「⚙️ 全局配置」首页总览文本（受控 HTML）。"""
    overridden_cnt = len(store.overridden_keys)
    lines = [
        "⚙️ <b>全局运行期配置中心</b>\n",
        f"当前内存缓存状态：已自定义 <code>{overridden_cnt}</code> 项（修改落库后即时生效，无需重启）\n",
    ]
    for cat_key in TOP_LEVEL_CATEGORY_KEYS:
        meta = GLOBAL_CONFIG_CATEGORIES[cat_key]
        lines.append(f"- <b>{html.escape(meta.title)}</b>：{html.escape(meta.description)}")
    lines.append("\n请选择下方分类进入查看与调整：")
    return "\n".join(lines)


def _build_gcfg_root_keyboard() -> InlineKeyboardMarkup:
    """构建「⚙️ 全局配置」首页两列分类键盘。"""
    cat_btns = [
        InlineKeyboardButton(
            text=GLOBAL_CONFIG_CATEGORIES[cat_key].short_label,
            callback_data=f"adm:gc:c:{cat_key}",
        )
        for cat_key in TOP_LEVEL_CATEGORY_KEYS
    ]
    rows = _grid_buttons(cat_btns, cols=2)
    rows.append([InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_gcfg_category_text(category: str, store: GlobalConfigStore) -> str:
    """渲染指定分类下的全部全局配置项明细（受控 HTML）。"""
    meta = GLOBAL_CONFIG_CATEGORIES[category]
    snap = store.get()
    specs = get_specs_by_category(category)
    lines = [f"<b>{html.escape(meta.title)}</b>\n{html.escape(meta.description)}\n"]
    for spec in specs:
        val = getattr(snap, spec.key)
        disp = html.escape(_format_scalar_value(spec, val, short=False))
        tag = " <i>(自定义)</i>" if store.is_overridden(spec.key) else ""
        lines.append(f"- <b>{html.escape(spec.label)}</b>：<code>{disp}</code>{tag}")
    if category == "proactive":
        s1_on = "🟢 已开启" if snap.proactive_stage1_systemone_enabled else "🔴 已关闭"
        lines.append(f"- <b>System-One 语义评估</b>：{s1_on}（点击下方入口配置详情）")
    lines.append("\n点击下方按钮切换开关或修改参数：")
    return "\n".join(lines)


def _build_gcfg_category_keyboard(category: str, store: GlobalConfigStore) -> InlineKeyboardMarkup:
    """构建指定分类下的参数操作键盘（两列排布）。"""
    meta = GLOBAL_CONFIG_CATEGORIES[category]
    snap = store.get()
    specs = get_specs_by_category(category)
    btns = [_build_spec_button(spec, getattr(snap, spec.key)) for spec in specs]
    rows = _grid_buttons(btns, cols=2)
    if category == "proactive":
        s1_tag = "🟢" if snap.proactive_stage1_systemone_enabled else "🔴"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🤖 System-One 语义评估（{s1_tag}）",
                    callback_data="adm:gc:c:proactive_systemone",
                )
            ]
        )
    if meta.parent_category:
        parent_meta = GLOBAL_CONFIG_CATEGORIES[meta.parent_category]
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🔙 返回{parent_meta.short_label}",
                    callback_data=f"adm:gc:c:{meta.parent_category}",
                )
            ]
        )
    else:
        rows.append([InlineKeyboardButton(text="🔙 返回全局配置", callback_data="adm:gcfg")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_gcfg_edit_text(spec: ConfigSpec, store: GlobalConfigStore) -> str:
    """渲染单项编辑输入提示文案（受控 HTML）。"""
    snap = store.get()
    cur_disp = html.escape(_format_scalar_value(spec, getattr(snap, spec.key), short=False))
    default_disp = (
        "未设置"
        if spec.is_secret
        else html.escape(_format_scalar_value(spec, spec.default, short=False))
    )
    return (
        f"⚙️ <b>{html.escape(spec.label)}</b>\n\n"
        f"- 当前值：<code>{cur_disp}</code>\n"
        f"- 默认值：<code>{default_disp}</code>\n\n"
        f"{spec.hint}\n发送 /cancel 可取消。"
    )


def _build_gcfg_edit_keyboard(spec: ConfigSpec, store: GlobalConfigStore) -> InlineKeyboardMarkup:
    """构建单项编辑键盘（自定义过时提供一键恢复默认）。"""
    rows: list[list[InlineKeyboardButton]] = []
    if store.is_overridden(spec.key):
        rows.append(
            [
                InlineKeyboardButton(
                    text="↩️ 恢复默认值",
                    callback_data=f"adm:gc:r:{spec.key}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 返回分类",
                callback_data=f"adm:gc:c:{spec.category}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
