"""群内 /persona 受控 HTML 面板文案与内联键盘渲染。"""

import html
import logging
from collections.abc import Sequence
from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    InaccessibleMessage,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from src.bot.handlers.admin.utils import (
    _build_pagination_row,
    _html_to_plain_fallback,
    _paginate_items,
)
from src.i18n import resolve_chat_locale, t
from src.services.persona import resolve_chat_persona, truncate_label

logger = logging.getLogger("chimey.persona")

GROUP_PERSONA_PAGE_SIZE = 6


def render_group_persona_panel_text(
    chat: Any,
    presets: Sequence[Any],
    page: int = 0,
    operator_name: str | None = None,
    locale: str | None = None,
) -> str:
    """渲染群内 /persona 受控 HTML 面板（仅展示转义后的名称与简介，严禁暴露提示词）。"""
    eff_locale = locale or resolve_chat_locale(getattr(chat, "language", None) if chat else None)
    state = resolve_chat_persona(chat)
    lines = [t("persona.panel.title", eff_locale)]
    if state.mode == "custom":
        lines.append(t("persona.panel.current_custom", eff_locale))
        return "\n".join(lines)

    if state.mode == "preset" and state.preset_name:
        current_line = t(
            "persona.panel.current_preset",
            eff_locale,
            name=html.escape(state.preset_name),
        )
        if state.preset_description:
            current_line += t(
                "persona.panel.desc_line",
                eff_locale,
                description=html.escape(state.preset_description),
            )
        lines.append(current_line)
    else:
        lines.append(t("persona.panel.current_default", eff_locale))

    if operator_name:
        lines.append(
            t("persona.panel.operator_line", eff_locale, operator=html.escape(operator_name))
        )

    if not presets:
        lines.append(t("persona.panel.empty", eff_locale))
        return "\n".join(lines)

    page_items, cur_page, total_pages = _paginate_items(presets, page, GROUP_PERSONA_PAGE_SIZE)
    page_hint = (
        t("persona.panel.page_hint", eff_locale, page=cur_page + 1, total=total_pages)
        if total_pages > 1
        else ""
    )
    lines.append(t("persona.panel.available_header", eff_locale, page_hint=page_hint))
    for preset in page_items:
        marker = "✅ " if state.mode == "preset" and state.preset_id == preset.id else "• "
        safe_name = html.escape(preset.name or "")
        desc_part = f" — {html.escape(preset.description)}" if preset.description else ""
        lines.append(f"{marker}<b>{safe_name}</b>{desc_part}")
    lines.append(t("persona.panel.admin_tip", eff_locale))
    return "\n".join(lines)


def build_group_persona_panel_keyboard(
    chat: Any,
    presets: Sequence[Any],
    page: int = 0,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """构建群内 /persona 面板内联键盘。"""
    eff_locale = locale or resolve_chat_locale(getattr(chat, "language", None) if chat else None)
    state = resolve_chat_persona(chat)
    if state.mode == "custom":
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=t("persona.btn.close", eff_locale),
                        callback_data="grp_persona:close",
                    )
                ]
            ]
        )

    page_items, cur_page, total_pages = _paginate_items(presets, page, GROUP_PERSONA_PAGE_SIZE)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"{'✅ ' if (state.mode == 'preset' and state.preset_id == preset.id) else '🎭 '}"
                f"{truncate_label(preset.name, 24)}",
                callback_data=f"grp_persona:set:{preset.id}:{cur_page}",
            )
        ]
        for preset in page_items
    ]
    nav_row = _build_pagination_row(
        cur_page, total_pages, "grp_persona:page", noop_cb="grp_persona:noop", locale=eff_locale
    )
    if nav_row:
        rows.append(nav_row)

    footer_row: list[InlineKeyboardButton] = []
    if state.mode == "preset":
        footer_row.append(
            InlineKeyboardButton(
                text=t("persona.btn.reset_default", eff_locale),
                callback_data=f"grp_persona:reset:{cur_page}",
            )
        )
    footer_row.append(
        InlineKeyboardButton(
            text=t("persona.btn.close", eff_locale),
            callback_data="grp_persona:close",
        )
    )
    rows.append(footer_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def edit_group_panel(
    callback: CallbackQuery, html_text: str, reply_markup: InlineKeyboardMarkup
) -> None:
    """原地刷新群内人设面板（遇实体解析报错自动降级纯文本，容错过期消息）。"""
    if not callback.message or isinstance(callback.message, InaccessibleMessage):
        return
    try:
        await callback.message.edit_text(html_text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        low = str(exc).lower()
        if "message is not modified" in low:
            return
        if "can't parse entities" in low or "inline url is invalid" in low:
            try:
                await callback.message.edit_text(
                    _html_to_plain_fallback(html_text),
                    parse_mode=None,
                    reply_markup=reply_markup,
                )
                return
            except Exception:
                pass
        logger.warning("刷新群内人设面板失败: %s", exc)
    except AttributeError:
        logger.debug("群内人设面板消息不可编辑（已过期或不可访问）")
