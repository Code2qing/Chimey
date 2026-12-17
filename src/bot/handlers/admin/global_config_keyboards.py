"""全局配置中心面板文本渲染与内联键盘构建（消费 GLOBAL_CONFIG_SPECS 单一数据源）。"""

import html
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.db.session import get_db_embedding_dimensions
from src.services.global_config import GlobalConfigStore
from src.services.global_config_schema import (
    GLOBAL_CONFIG_CATEGORIES,
    ConfigSpec,
    get_specs_by_category,
)
from src.services.llm_config import mask_api_key

from .utils import _grid_buttons

_CHOICE_DISPLAY_LABELS: dict[str, dict[str, str]] = {
    "usage_footer_mode": {
        "auto": "自动(有单价显示)",
        "on": "始终显示",
        "off": "始终隐藏",
    },
}


def _format_scalar_value(spec: ConfigSpec, value: Any, *, short: bool = False) -> str:
    """将配置项当前值格式化为适合面板正文或按钮展示的纯文本。"""
    if spec.is_secret:
        return mask_api_key(str(value) if value else None)
    if spec.value_type == "bool":
        return "🟢 开启" if value else "🔴 关闭"
    if spec.value_type == "choice":
        mapped = _CHOICE_DISPLAY_LABELS.get(spec.key, {}).get(str(value))
        if mapped:
            return mapped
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


_GCFG_ROOT_LAYOUT: tuple[tuple[str, str, str, str] | str, ...] = (
    (
        "🌐 模型与供应商",
        "🌐 模型与供应商",
        "供应商密钥、模型单价、全局角色绑定、调用超时与视觉参数",
        "adm:llmhub",
    ),
    "retrieval",
    (
        "🔊 语音与 TTS",
        "🔊 语音与 TTS",
        "TTS 供应商、音色试听、全局默认阈值与合成超时",
        "adm:ttshub",
    ),
    "web_search",
    "proactive",
    "general",
    "pipeline",
)


def _iter_gcfg_root_entries() -> list[tuple[str, str, str, str]]:
    """从 GLOBAL_CONFIG_CATEGORIES 单源组装全局配置中心首页的 7 个导航入口。"""
    entries: list[tuple[str, str, str, str]] = []
    for item in _GCFG_ROOT_LAYOUT:
        if isinstance(item, str):
            meta = GLOBAL_CONFIG_CATEGORIES[item]
            entries.append((meta.title, meta.short_label, meta.description, f"adm:gc:c:{meta.key}"))
        else:
            entries.append(item)
    return entries


def _render_gcfg_root_text(store: GlobalConfigStore) -> str:
    """渲染「⚙️ 全局配置」首页总览文本（受控 HTML）。"""
    overridden_cnt = len(store.overridden_keys)
    lines = [
        "⚙️ <b>全局配置中心</b>\n",
        f"运行期参数自定义：<code>{overridden_cnt}</code> 项（修改落库后即时生效，无需重启）\n",
    ]
    for title, _label, desc, _cb in _iter_gcfg_root_entries():
        lines.append(f"- <b>{html.escape(title)}</b>：{html.escape(desc)}")
    lines.append("\n请选择下方模块进入查看与调整：")
    return "\n".join(lines)


def _build_gcfg_root_keyboard() -> InlineKeyboardMarkup:
    """构建「⚙️ 全局配置」首页两列导航键盘（7 个内聚模块 + 返回控制台）。"""
    entry_btns = [
        InlineKeyboardButton(text=short_label, callback_data=cb_data)
        for _title, short_label, _desc, cb_data in _iter_gcfg_root_entries()
    ]
    rows = _grid_buttons(entry_btns, cols=2)
    rows.append([InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_gcfg_category_text(
    category: str,
    store: GlobalConfigStore,
    *,
    retrieval_stats: tuple[int, int] | None = None,
) -> str:
    """渲染指定分类下的全部全局配置项明细（受控 HTML）。"""
    meta = GLOBAL_CONFIG_CATEGORIES[category]
    snap = store.get()
    specs = get_specs_by_category(category)
    lines = [f"<b>{html.escape(meta.title)}</b>\n{html.escape(meta.description)}\n"]
    if category == "retrieval":
        db_dim = get_db_embedding_dimensions()
        lines.append(f"- <b>数据库向量列维度（只读）</b>：<code>{db_dim} 维</code>（由首次部署 <code>EMBEDDING_DIMENSIONS</code> 决定）")
        if retrieval_stats is not None:
            embedded_cnt, pending_cnt = retrieval_stats
            lines.append(
                f"- <b>向量化进度</b>：已向量化 <code>{embedded_cnt}</code> 块 ｜ 窗口内待补全 <code>{pending_cnt}</code> 块"
            )
    for spec in specs:
        val = getattr(snap, spec.key)
        disp = html.escape(_format_scalar_value(spec, val, short=False))
        tag = " <i>(自定义)</i>" if store.is_overridden(spec.key) else ""
        lines.append(f"- <b>{html.escape(spec.label)}</b>：<code>{disp}</code>{tag}")
    if category == "proactive":
        s1_on = "🟢 已开启" if snap.proactive_stage1_systemone_enabled else "🔴 已关闭"
        lines.append(f"- <b>Jev 语义初筛</b>：{s1_on}（可选，点击下方入口配置）")
    lines.append("\n点击下方按钮切换开关、使用向导或微调单项参数：")
    return "\n".join(lines)


def _build_gcfg_category_keyboard(category: str, store: GlobalConfigStore) -> InlineKeyboardMarkup:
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
                    text="⚡ 一键开启 Embedding",
                    callback_data="adm:gc:t:embedding_enabled",
                )
            )
        if snap.rerank_model and snap.rerank_api_base and not snap.rerank_enabled:
            quick_enable_row.append(
                InlineKeyboardButton(
                    text="⚡ 一键开启 Rerank",
                    callback_data="adm:gc:t:rerank_enabled",
                )
            )
        if quick_enable_row:
            rows.append(quick_enable_row)
        rows.extend(
            [
                [
                    InlineKeyboardButton(text="🧭 Embedding 接入向导", callback_data="adm:ret:wiz:embed"),
                    InlineKeyboardButton(text="🔌 测试 Embedding", callback_data="adm:ret:test:embed"),
                ],
                [
                    InlineKeyboardButton(text="🧭 Rerank 接入向导", callback_data="adm:ret:wiz:rerank"),
                    InlineKeyboardButton(text="🔌 测试 Rerank", callback_data="adm:ret:test:rerank"),
                ],
            ]
        )
    btns = [_build_spec_button(spec, getattr(snap, spec.key)) for spec in specs]
    rows.extend(_grid_buttons(btns, cols=2))
    if category == "retrieval":
        rows.append(
            [InlineKeyboardButton(text="🧹 清空存量向量（换模型重算）", callback_data="adm:ret:clearvec")]
        )
    if category == "proactive":
        s1_tag = "🟢" if snap.proactive_stage1_systemone_enabled else "🔴"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🤖 Jev 语义初筛（{s1_tag}）",
                    callback_data="adm:gc:c:proactive_systemone",
                )
            ]
        )
    if meta.parent_callback:
        parent_text = f"🔙 返回{meta.parent_label}" if meta.parent_label else "🔙 返回"
        rows.append([InlineKeyboardButton(text=parent_text, callback_data=meta.parent_callback)])
    elif meta.parent_category:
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
    meta = GLOBAL_CONFIG_CATEGORIES.get(spec.category)
    if meta and meta.host_direct and meta.parent_callback:
        back_text = f"🔙 返回{meta.parent_label}" if meta.parent_label else "🔙 返回"
        back_cb = meta.parent_callback
    else:
        back_text = "🔙 返回分类"
        back_cb = f"adm:gc:c:{spec.category}"
    rows.append([InlineKeyboardButton(text=back_text, callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
