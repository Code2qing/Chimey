"""预设人设管理与群组选用预设的受控 HTML 面板文本与内联键盘渲染。"""

import html
from collections.abc import Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.services.persona import (
    format_prompt_preview,
    resolve_chat_persona,
    truncate_label,
)

from .utils import _build_pagination_row, _paginate_items

PERSONAS_PAGE_SIZE = 6


def _render_presets_list_text(items: Sequence[tuple[Any, int]]) -> str:
    """渲染超管控制台「🎭 预设人设管理」列表正文（受控 HTML）。"""
    total = len(items)
    if total == 0:
        return (
            "🎭 <b>预设人设管理</b>\n\n"
            "当前尚未添加任何预设人设。\n"
            "点击下方「➕ 添加预设人设」创建后，可在群组设置中一键选用，群管理员亦可在群内 <code>/persona</code> 切换。"
        )
    return (
        f"🎭 <b>预设人设管理</b>（共 <code>{total}</code> 个）\n\n"
        "修改预设内容后，所有绑定该预设的群组将实时同步生效。\n"
        "点击下方预设查看详情、编辑或删除："
    )


def _build_presets_list_keyboard(
    items: Sequence[tuple[Any, int]], page: int = 0
) -> InlineKeyboardMarkup:
    """构建带分页导航的预设人设列表键盘。"""
    page_items, cur_page, total_pages = _paginate_items(items, page, PERSONAS_PAGE_SIZE)
    rows: list[list[InlineKeyboardButton]] = []
    for preset, chat_count in page_items:
        label = f"🎭 {truncate_label(preset.name, 22)}（{chat_count}群）"
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"adm:persona:view:{preset.id}")]
        )
    nav_row = _build_pagination_row(cur_page, total_pages, "adm:personas")
    if nav_row:
        rows.append(nav_row)
    rows.append(
        [
            InlineKeyboardButton(text="➕ 添加预设人设", callback_data="adm:persona:add"),
            InlineKeyboardButton(text="📥 一键导入示例人设", callback_data="adm:persona:import_tpl"),
        ]
    )
    rows.append([InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_preset_detail_text(preset: Any, bound_count: int) -> str:
    """渲染单个预设人设详情正文（受控 HTML，所有动态字段严格转义）。"""
    safe_name = html.escape(preset.name or "")
    safe_desc = html.escape(preset.description) if preset.description else "（未设置）"
    safe_preview = html.escape(format_prompt_preview(preset.prompt or ""))
    tts_voice = getattr(preset, "tts_voice", None)
    voice_disp = (
        f"<code>{html.escape(tts_voice.display_name)}</code>"
        if tts_voice is not None and getattr(tts_voice, "display_name", None)
        else "跟随全局默认"
    )
    return (
        f"🎭 <b>预设人设详情</b>\n\n"
        f"- <b>名称</b>：{safe_name}\n"
        f"- <b>对外简介</b>：{safe_desc}\n"
        f"- <b>默认音色</b>：{voice_disp}\n"
        f"- <b>绑定群数</b>：<code>{bound_count}</code> 个\n\n"
        f"<b>提示词正文</b>：\n<blockquote>{safe_preview}</blockquote>"
    )


def _build_preset_detail_keyboard(preset_id: int) -> InlineKeyboardMarkup:
    """构建单个预设人设详情操作键盘。"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✏️ 修改名称", callback_data=f"adm:persona:edit:{preset_id}:name"
                ),
                InlineKeyboardButton(
                    text="📝 修改简介", callback_data=f"adm:persona:edit:{preset_id}:description"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📜 修改提示词", callback_data=f"adm:persona:edit:{preset_id}:prompt"
                ),
                InlineKeyboardButton(
                    text="🔊 绑定默认音色", callback_data=f"adm:persona:tts:{preset_id}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗑️ 删除预设", callback_data=f"adm:persona:del:{preset_id}"
                ),
                InlineKeyboardButton(text="🔙 返回预设列表", callback_data="adm:personas:0"),
            ],
        ]
    )


def _render_preset_delete_confirm_text(preset: Any, bound_count: int) -> str:
    """渲染删除预设人设的二次确认文案（受控 HTML）。"""
    safe_name = html.escape(preset.name or "")
    impact = (
        f"⚠️ 当前有 <b><code>{bound_count}</code></b> 个群组正在使用该预设，删除后这些群组将自动恢复为系统默认人设。"
        if bound_count > 0
        else "当前暂无群组绑定该预设。"
    )
    return (
        f"🗑️ <b>确认删除预设人设</b>\n\n"
        f"确定要删除预设「<b>{safe_name}</b>」吗？\n\n"
        f"{impact}"
    )


def _render_group_preset_picker_text(chat: Any, presets: Sequence[Any]) -> str:
    """渲染群组后台「选择预设人设」面板正文（受控 HTML）。"""
    safe_title = html.escape(chat.title or "未知群组")
    state = resolve_chat_persona(chat)
    if state.mode == "preset" and state.preset_name:
        current = f"当前已绑定预设：<b>{html.escape(state.preset_name)}</b>"
    elif state.mode == "custom":
        current = "当前为<b>手动自定义人设</b>（选择预设后将覆盖自定义人设）"
    else:
        current = "当前为<b>系统默认人设</b>"

    if not presets:
        return (
            f"🎭 <b>为群组选择预设人设</b>\n"
            f"<b>{safe_title}</b> (<code>{chat.chat_id}</code>)\n\n"
            f"{current}\n\n"
            "当前尚未创建任何预设人设，请先在控制台「🎭 预设人设」中添加。"
        )
    return (
        f"🎭 <b>为群组选择预设人设</b>\n"
        f"<b>{safe_title}</b> (<code>{chat.chat_id}</code>)\n\n"
        f"{current}\n\n"
        "点击下方预设即可绑定（后续修改预设时本群将实时同步）："
    )


def _build_group_preset_picker_keyboard(
    chat: Any, presets: Sequence[Any], page: int = 0
) -> InlineKeyboardMarkup:
    """构建群组后台「选择预设人设」分页键盘。"""
    cid = chat.chat_id
    state = resolve_chat_persona(chat)
    current_preset_id = state.preset_id if state.mode == "preset" else None
    page_items, cur_page, total_pages = _paginate_items(presets, page, PERSONAS_PAGE_SIZE)

    rows: list[list[InlineKeyboardButton]] = []
    for preset in page_items:
        prefix = "✅ " if preset.id == current_preset_id else ""
        desc_hint = f" · {truncate_label(preset.description, 12)}" if preset.description else ""
        label = f"{prefix}{truncate_label(preset.name, 16)}{desc_hint}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"adm:prompt_setpreset:{cid}:{preset.id}"
                )
            ]
        )

    nav_row = _build_pagination_row(cur_page, total_pages, f"adm:prompt_presets:{cid}")
    if nav_row:
        rows.append(nav_row)
    if not presets:
        rows.append(
            [InlineKeyboardButton(text="➕ 去添加预设人设", callback_data="adm:persona:add")]
        )
    rows.append([InlineKeyboardButton(text="🔙 返回人设配置", callback_data=f"adm:promptmenu:{cid}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
