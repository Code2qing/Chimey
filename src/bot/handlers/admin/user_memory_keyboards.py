"""超管控制台：单群用户记忆与群公共常识子面板的文本渲染与内联键盘构建。"""

from __future__ import annotations

import html
from datetime import datetime
from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.db.user_memory_models import GroupMemory
from src.i18n import t
from src.services.user_memory.constants import (
    DEFAULT_GROUP_MEMORY_MAX_ITEMS,
    DEFAULT_USER_MEMORY_DAILY_EXTRACT_LIMIT,
    DEFAULT_USER_MEMORY_MAX_ITEMS,
    MEMORY_MODE_AUTO_BACKGROUND,
    MEMORY_MODE_EXPLICIT_ONLY,
    MEMORY_MODE_INTERACTIVE,
    MEMORY_MODE_OFF,
    normalize_user_memory_mode,
)
from src.utils.timezone import format_datetime_for_chat


def get_memory_mode_label(mode: str | None, locale: str | None = None, *, short: bool = False) -> str:
    norm = normalize_user_memory_mode(mode)
    prefix = "adm.umem.mode_short" if short else "adm.umem.mode"
    return t(f"{prefix}.{norm}", locale)


def render_admin_user_memory_text(
    chat: Any,
    stats: dict[str, Any],
    group_count: int,
    *,
    locale: str | None = None,
) -> str:
    mode = normalize_user_memory_mode(getattr(chat, "user_memory_mode", None))
    max_items = getattr(chat, "user_memory_max_items", DEFAULT_USER_MEMORY_MAX_ITEMS)
    if not isinstance(max_items, int) or isinstance(max_items, bool):
        max_items = DEFAULT_USER_MEMORY_MAX_ITEMS
    daily_limit = getattr(chat, "user_memory_daily_extract_limit", DEFAULT_USER_MEMORY_DAILY_EXTRACT_LIMIT)
    if not isinstance(daily_limit, int) or isinstance(daily_limit, bool):
        daily_limit = DEFAULT_USER_MEMORY_DAILY_EXTRACT_LIMIT
    last_run_at = stats.get("last_run_at")
    last_run_str = (
        f"<code>{html.escape(format_datetime_for_chat(last_run_at, chat.timezone or 'Asia/Shanghai'))}</code>"
        if isinstance(last_run_at, datetime)
        else t("adm.umem.panel.never_run", locale)
    )
    return t(
        "adm.umem.panel.body",
        locale,
        title=html.escape(chat.title or t("common.unknown_group", locale)),
        chat_id=chat.chat_id,
        mode=html.escape(get_memory_mode_label(mode, locale)),
        max_items=max_items,
        daily_limit=daily_limit,
        user_count=stats.get("user_count", 0),
        total_count=stats.get("total_count", 0),
        explicit_count=stats.get("explicit_count", 0),
        inferred_count=stats.get("inferred_count", 0),
        group_count=group_count,
        group_max=DEFAULT_GROUP_MEMORY_MAX_ITEMS,
        last_run=last_run_str,
    )


def build_admin_user_memory_keyboard(
    chat: Any,
    group_count: int,
    *,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    cid = chat.chat_id
    mode = normalize_user_memory_mode(getattr(chat, "user_memory_mode", None))
    max_items = getattr(chat, "user_memory_max_items", DEFAULT_USER_MEMORY_MAX_ITEMS)
    if not isinstance(max_items, int) or isinstance(max_items, bool):
        max_items = DEFAULT_USER_MEMORY_MAX_ITEMS
    daily_limit = getattr(chat, "user_memory_daily_extract_limit", DEFAULT_USER_MEMORY_DAILY_EXTRACT_LIMIT)
    if not isinstance(daily_limit, int) or isinstance(daily_limit, bool):
        daily_limit = DEFAULT_USER_MEMORY_DAILY_EXTRACT_LIMIT

    def _mode_btn(target: str) -> InlineKeyboardButton:
        label = get_memory_mode_label(target, locale)
        prefix = "✅ " if mode == target else ""
        return InlineKeyboardButton(
            text=f"{prefix}{label}",
            callback_data=f"adm:umem_mode:{cid}:{target}",
        )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_mode_btn(MEMORY_MODE_OFF), _mode_btn(MEMORY_MODE_EXPLICIT_ONLY)],
            [_mode_btn(MEMORY_MODE_INTERACTIVE), _mode_btn(MEMORY_MODE_AUTO_BACKGROUND)],
            [
                InlineKeyboardButton(
                    text=t("adm.umem.btn.max_items", locale, val=max_items),
                    callback_data=f"adm:umem_max:{cid}",
                ),
                InlineKeyboardButton(
                    text=t("adm.umem.btn.daily_limit", locale, val=daily_limit),
                    callback_data=f"adm:umem_daily:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t(
                        "adm.umem.btn.group_mem",
                        locale,
                        count=group_count,
                        max_items=DEFAULT_GROUP_MEMORY_MAX_ITEMS,
                    ),
                    callback_data=f"adm:gmem:{cid}",
                ),
                InlineKeyboardButton(
                    text=t("adm.umem.btn.clear_inferred", locale),
                    callback_data=f"adm:umem_clr:{cid}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("adm.btn.back_chat", locale),
                    callback_data=f"adm:menu:{cid}",
                )
            ],
        ]
    )


def build_clear_inferred_confirm_keyboard(
    chat_id: int, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("adm.umem.btn.confirm_clear_inferred", locale),
                    callback_data=f"adm:umem_clry:{chat_id}",
                ),
                InlineKeyboardButton(
                    text=t("common.btn.cancel", locale),
                    callback_data=f"adm:umem:{chat_id}",
                ),
            ]
        ]
    )


def render_admin_group_memory_text(
    chat: Any,
    items: list[GroupMemory],
    *,
    locale: str | None = None,
) -> str:
    header = t(
        "adm.gmem.panel.header",
        locale,
        title=html.escape(chat.title or t("common.unknown_group", locale)),
        chat_id=chat.chat_id,
        count=len(items),
        max_items=DEFAULT_GROUP_MEMORY_MAX_ITEMS,
    )
    if not items:
        return header + t("adm.gmem.panel.empty", locale)
    lines = [header]
    for item in items:
        lines.append(
            f"• <code>#{item.id}</code> [{html.escape(item.category)}] {html.escape(item.content)}"
        )
    return "\n".join(lines)


def build_admin_group_memory_keyboard(
    chat_id: int,
    items: list[GroupMemory],
    *,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=t("adm.gmem.btn.add", locale), callback_data=f"adm:gmem_add:{chat_id}")]
    ]
    for item in items[:10]:
        preview = item.content if len(item.content) <= 14 else f"{item.content[:14]}…"
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("adm.gmem.btn.del_item", locale, id=item.id, preview=preview),
                    callback_data=f"adm:gmem_del:{chat_id}:{item.id}",
                )
            ]
        )
    if items:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("adm.gmem.btn.clear_all", locale),
                    callback_data=f"adm:gmem_clr:{chat_id}",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=t("adm.gmem.btn.back_umem", locale), callback_data=f"adm:umem:{chat_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
