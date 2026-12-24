"""预设人设管理与群组选用预设的受控 HTML 面板文本与内联键盘渲染。"""

import html
from collections.abc import Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.i18n import t
from src.services.persona import (
    format_prompt_preview,
    resolve_chat_persona,
    truncate_label,
)

from .utils import _build_pagination_row, _paginate_items

PERSONAS_PAGE_SIZE = 6


def _render_presets_list_text(
    items: Sequence[tuple[Any, int]], *, locale: str | None = None
) -> str:
    """渲染超管控制台「🎭 预设人设管理」列表正文（受控 HTML）。"""
    total = len(items)
    if total == 0:
        return t("adm.persona.list_empty", locale)
    return t("adm.persona.list_body", locale, total=total)


def _build_presets_list_keyboard(
    items: Sequence[tuple[Any, int]], page: int = 0, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建带分页导航的预设人设列表键盘。"""
    page_items, cur_page, total_pages = _paginate_items(items, page, PERSONAS_PAGE_SIZE)
    rows: list[list[InlineKeyboardButton]] = []
    for preset, chat_count in page_items:
        label = t(
            "adm.persona.item_label",
            locale,
            name=truncate_label(preset.name, 22),
            count=chat_count,
        )
        rows.append(
            [InlineKeyboardButton(text=label, callback_data=f"adm:persona:view:{preset.id}")]
        )
    nav_row = _build_pagination_row(cur_page, total_pages, "adm:personas", locale=locale)
    if nav_row:
        rows.append(nav_row)
    rows.append(
        [
            InlineKeyboardButton(text=t("adm.persona.btn.add", locale), callback_data="adm:persona:add"),
            InlineKeyboardButton(
                text=t("adm.persona.btn.import_tpl", locale), callback_data="adm:persona:import_tpl"
            ),
        ]
    )
    rows.append([InlineKeyboardButton(text=t("adm.btn.back_root", locale), callback_data="adm:root")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _render_preset_detail_text(
    preset: Any, bound_count: int, *, locale: str | None = None
) -> str:
    """渲染单个预设人设详情正文（受控 HTML，所有动态字段严格转义）。"""
    safe_name = html.escape(preset.name or "")
    safe_desc = (
        html.escape(preset.description)
        if preset.description
        else t("adm.persona.desc_unset", locale)
    )
    safe_preview = html.escape(format_prompt_preview(preset.prompt or "", locale=locale))
    tts_voice = getattr(preset, "tts_voice", None)
    voice_disp = (
        f"<code>{html.escape(tts_voice.display_name)}</code>"
        if tts_voice is not None and getattr(tts_voice, "display_name", None)
        else t("adm.persona.voice_follow_global", locale)
    )
    return t(
        "adm.persona.detail",
        locale,
        name=safe_name,
        desc=safe_desc,
        voice=voice_disp,
        count=bound_count,
        preview=safe_preview,
    )


def _build_preset_detail_keyboard(
    preset_id: int, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建单个预设人设详情操作键盘。"""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("adm.persona.btn.edit_name", locale),
                    callback_data=f"adm:persona:edit:{preset_id}:name",
                ),
                InlineKeyboardButton(
                    text=t("adm.persona.btn.edit_desc", locale),
                    callback_data=f"adm:persona:edit:{preset_id}:description",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("adm.persona.btn.edit_prompt", locale),
                    callback_data=f"adm:persona:edit:{preset_id}:prompt",
                ),
                InlineKeyboardButton(
                    text=t("adm.persona.btn.bind_voice", locale),
                    callback_data=f"adm:persona:tts:{preset_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("adm.persona.btn.delete", locale),
                    callback_data=f"adm:persona:del:{preset_id}",
                ),
                InlineKeyboardButton(
                    text=t("adm.persona.btn.back_list", locale),
                    callback_data="adm:personas:0",
                ),
            ],
        ]
    )


def _render_preset_delete_confirm_text(
    preset: Any, bound_count: int, *, locale: str | None = None
) -> str:
    """渲染删除预设人设的二次确认文案（受控 HTML）。"""
    safe_name = html.escape(preset.name or "")
    impact = (
        t("adm.persona.del_impact", locale, count=bound_count)
        if bound_count > 0
        else t("adm.persona.del_no_impact", locale)
    )
    return t("adm.persona.del_confirm", locale, name=safe_name, impact=impact)


def _render_group_preset_picker_text(
    chat: Any, presets: Sequence[Any], *, locale: str | None = None
) -> str:
    """渲染群组后台「选择预设人设」面板正文（受控 HTML）。"""
    safe_title = html.escape(chat.title or t("common.unknown_group", locale))
    state = resolve_chat_persona(chat)
    if state.mode == "preset" and state.preset_name:
        current = t("adm.persona.picker.cur_preset", locale, name=html.escape(state.preset_name))
    elif state.mode == "custom":
        current = t("adm.persona.picker.cur_custom", locale)
    else:
        current = t("adm.persona.picker.cur_default", locale)

    key = "adm.persona.picker.empty" if not presets else "adm.persona.picker.body"
    return t(key, locale, title=safe_title, chat_id=chat.chat_id, current=current)


def _build_group_preset_picker_keyboard(
    chat: Any, presets: Sequence[Any], page: int = 0, *, locale: str | None = None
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

    nav_row = _build_pagination_row(
        cur_page, total_pages, f"adm:prompt_presets:{cid}", locale=locale
    )
    if nav_row:
        rows.append(nav_row)
    if not presets:
        rows.append(
            [InlineKeyboardButton(text=t("adm.persona.btn.go_add", locale), callback_data="adm:persona:add")]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=t("adm.persona.btn.back_promptmenu", locale),
                callback_data=f"adm:promptmenu:{cid}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
