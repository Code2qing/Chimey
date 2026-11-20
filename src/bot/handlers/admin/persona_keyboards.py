"""预设人设管理与群组选用预设的面板文本与内联键盘渲染。"""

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
    """渲染超管控制台「🎭 预设人设管理」列表正文。"""
    total = len(items)
    if total == 0:
        return (
            "🎭 **预设人设管理**\n\n"
            "当前尚未添加任何预设人设。\n"
            "点击下方「➕ 添加预设人设」创建后，可在群组设置中一键选用，群管理员亦可在群内 `/persona` 切换。"
        )
    return (
        f"🎭 **预设人设管理**（共 `{total}` 个）\n\n"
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
            InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_preset_detail_text(preset: Any, bound_count: int) -> str:
    """渲染单个预设人设详情正文（含对外简介、绑定群数与底层提示词预览）。"""
    desc = preset.description or "（未设置）"
    preview = format_prompt_preview(preset.prompt or "")
    return (
        f"🎭 **预设人设详情**\n\n"
        f"- **名称**：{preset.name}\n"
        f"- **对外简介**：{desc}\n"
        f"- **绑定群数**：`{bound_count}` 个\n\n"
        f"**提示词正文**：\n> {preview}"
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
                    text="🗑️ 删除预设", callback_data=f"adm:persona:del:{preset_id}"
                ),
            ],
            [InlineKeyboardButton(text="🔙 返回预设列表", callback_data="adm:personas:0")],
        ]
    )


def _render_preset_delete_confirm_text(preset: Any, bound_count: int) -> str:
    """渲染删除预设人设的二次确认文案。"""
    impact = (
        f"⚠️ 当前有 **`{bound_count}`** 个群组正在使用该预设，删除后这些群组将自动恢复为系统默认人设。"
        if bound_count > 0
        else "当前暂无群组绑定该预设。"
    )
    return (
        f"🗑️ **确认删除预设人设**\n\n"
        f"确定要删除预设「**{preset.name}**」吗？\n\n"
        f"{impact}"
    )


def _render_group_preset_picker_text(chat: Any, presets: Sequence[Any]) -> str:
    """渲染群组后台「选择预设人设」面板正文。"""
    state = resolve_chat_persona(chat)
    if state.mode == "preset" and state.preset_name:
        current = f"当前已绑定预设：**{state.preset_name}**"
    elif state.mode == "custom":
        current = "当前为**手动自定义人设**（选择预设后将覆盖自定义人设）"
    else:
        current = "当前为**系统默认人设**"

    if not presets:
        return (
            f"🎭 **为群组选择预设人设**\n"
            f"**{chat.title or '未知群组'}** (`{chat.chat_id}`)\n\n"
            f"{current}\n\n"
            "当前尚未创建任何预设人设，请先在控制台「🎭 预设人设」中添加。"
        )
    return (
        f"🎭 **为群组选择预设人设**\n"
        f"**{chat.title or '未知群组'}** (`{chat.chat_id}`)\n\n"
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
