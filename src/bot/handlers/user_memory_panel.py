"""群友私聊自助记忆面板（/memory Deep Link）文本渲染与内联键盘构建。"""

from __future__ import annotations

import html

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from src.bot.handlers.admin.utils import _build_pagination_row, _grid_buttons, _paginate_items
from src.db.user_memory_models import UserMemory, UserMemorySetting
from src.i18n import t
from src.services.user_memory.constants import SOURCE_EXPLICIT

USER_MEMORY_DM_PAGE_SIZE = 6


def _format_cat_label(category: str, locale: str | None) -> str:
    return t(f"umem.cat.{category}", locale)


def render_user_memory_dm_text(
    *,
    chat_title: str,
    memories: list[UserMemory],
    setting: UserMemorySetting | None,
    page: int = 0,
    locale: str | None = None,
) -> tuple[str, list[UserMemory], int, int]:
    """渲染私聊中用户在某群的记忆档案正文（受控 HTML），返回 (text, page_items, cur_page, total_pages)。"""
    mem_on = setting.memory_enabled if setting is not None else True
    auto_on = setting.auto_extract_enabled if setting is not None else True
    mem_state = f"🟢 {t('common.status.on', locale)}" if mem_on else f"🔴 {t('common.status.off', locale)}"
    auto_state = f"🟢 {t('common.status.on', locale)}" if auto_on else f"🔴 {t('common.status.off', locale)}"

    header = t(
        "umem.dm.header",
        locale,
        title=html.escape(chat_title or t("common.unknown_group", locale)),
        mem_state=mem_state,
        auto_state=auto_state,
        total=len(memories),
    )
    page_items, cur_page, total_pages = _paginate_items(memories, page, USER_MEMORY_DM_PAGE_SIZE)
    if not page_items:
        return header + t("umem.dm.empty", locale), [], cur_page, total_pages

    lines = [header]
    for item in page_items:
        icon = "📌" if item.source_type == SOURCE_EXPLICIT else "✨"
        cat_label = html.escape(_format_cat_label(item.category, locale))
        safe_content = html.escape(item.content or "")
        lines.append(f"{icon} <code>#{item.id}</code> [{cat_label}] {safe_content}")
    return "\n".join(lines), page_items, cur_page, total_pages


def build_user_memory_dm_keyboard(
    *,
    chat_id: int,
    page_items: list[UserMemory],
    setting: UserMemorySetting | None,
    cur_page: int,
    total_pages: int,
    has_any_memories: bool,
    locale: str | None = None,
) -> InlineKeyboardMarkup:
    """构建私聊自助管理记忆的内联键盘。"""
    rows: list[list[InlineKeyboardButton]] = []
    if page_items:
        del_btns = [
            InlineKeyboardButton(
                text=t("umem.dm.btn.del", locale, id=item.id),
                callback_data=f"umem:del:{chat_id}:{item.id}:{cur_page}",
            )
            for item in page_items
        ]
        rows.extend(_grid_buttons(del_btns, cols=2))

    nav = _build_pagination_row(
        cur_page, total_pages, f"umem:p:{chat_id}", noop_cb="umem:noop", locale=locale
    )
    if nav:
        rows.append(nav)

    mem_on = setting.memory_enabled if setting is not None else True
    auto_on = setting.auto_extract_enabled if setting is not None else True
    on_label = f"🟢{t('common.status.on', locale)}"
    off_label = f"🔴{t('common.status.off', locale)}"
    rows.append(
        [
            InlineKeyboardButton(
                text=t("umem.dm.btn.toggle_auto", locale, state=on_label if auto_on else off_label),
                callback_data=f"umem:tauto:{chat_id}:{cur_page}",
            ),
            InlineKeyboardButton(
                text=t("umem.dm.btn.toggle_mem", locale, state=on_label if mem_on else off_label),
                callback_data=f"umem:tmem:{chat_id}:{cur_page}",
            ),
        ]
    )
    if has_any_memories:
        rows.append(
            [
                InlineKeyboardButton(
                    text=t("umem.dm.btn.clear_all", locale),
                    callback_data=f"umem:clr:{chat_id}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_user_memory_clear_confirm_keyboard(
    chat_id: int, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("umem.dm.btn.confirm_clear", locale),
                    callback_data=f"umem:clry:{chat_id}",
                ),
                InlineKeyboardButton(
                    text=t("common.btn.cancel", locale),
                    callback_data=f"umem:p:{chat_id}:0",
                ),
            ]
        ]
    )


def build_group_memory_deeplink_keyboard(
    bot_username: str, chat_id: int, *, locale: str | None = None
) -> InlineKeyboardMarkup:
    url = f"https://t.me/{bot_username}?start=mem_{chat_id}"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t("umem.group.btn_open_dm", locale), url=url)]]
    )
