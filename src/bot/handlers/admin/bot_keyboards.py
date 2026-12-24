"""多机器人状态总览与群组归属切换内联键盘渲染。"""

from collections.abc import Sequence
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.manager import BotInfo
from src.i18n import t


def _format_bot_button_label(info: BotInfo) -> str:
    if info.username:
        return f"@{info.username} ({info.display_name})"
    return f"{info.display_name} ({info.bot_id})"


def _build_bots_keyboard(
    bots: Sequence[BotInfo], *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建当前在线 Bot 只读列表键盘。"""
    buttons = [
        [
            InlineKeyboardButton(
                text=f"🟢 {_format_bot_button_label(b)}",
                callback_data=f"adm:bot:view:{b.bot_id}",
            )
        ]
        for b in bots
    ]
    buttons.append(
        [InlineKeyboardButton(text=t("adm.btn.back_root", locale), callback_data="adm:root")]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _build_bot_detail_keyboard(
    chats: Sequence[Any] = (), *, locale: str | None = None
) -> InlineKeyboardMarkup:
    """构建单个在线 Bot 的详情与管辖群快捷跳转键盘。"""
    rows: list[list[InlineKeyboardButton]] = []
    for c in list(chats)[:10]:
        icon = "🟢" if getattr(c, "is_active", False) else "🔴"
        title = getattr(c, "title", None) or f"Chat {c.chat_id}"
        rows.append(
            [InlineKeyboardButton(text=f"{icon} {title}", callback_data=f"adm:menu:{c.chat_id}")]
        )
    rows.append(
        [InlineKeyboardButton(text=t("adm.bots.btn.back_list", locale), callback_data="adm:bots")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_assign_bot_keyboard(
    chat_id: int,
    bots: Sequence[BotInfo],
    current_bot_id: int | None,
    *,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """构建群组负责机器人手动切换与恢复自动分配键盘。"""
    buttons: list[list[InlineKeyboardButton]] = []
    for b in bots:
        check_mark = "✅ " if b.bot_id == current_bot_id else ""
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{check_mark}{_format_bot_button_label(b)}",
                    callback_data=f"adm:cbot_set:{chat_id}:{b.bot_id}",
                )
            ]
        )
    auto_mark = "✅ " if current_bot_id is None else ""
    buttons.append(
        [
            InlineKeyboardButton(
                text=f"{auto_mark}{t('adm.bots.btn.auto_assign', locale)}",
                callback_data=f"adm:cbot_clear:{chat_id}",
            )
        ]
    )
    buttons.append(
        [
            InlineKeyboardButton(
                text=t("adm.btn.back_basic", locale), callback_data=f"adm:basic:{chat_id}"
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)
