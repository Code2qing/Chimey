"""多机器人管理面板内联键盘渲染。"""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def _build_bots_keyboard(bots: list) -> InlineKeyboardMarkup:
    """构建机器人资产列表键盘。"""
    buttons = []
    for b in bots:
        icon = "🟢" if b.is_active else "🔴"
        default_tag = " [主控]" if b.is_default else ""
        btn_text = f"{icon} @{b.username}{default_tag} ({b.display_name})"
        buttons.append(
            [InlineKeyboardButton(text=btn_text, callback_data=f"adm:bot:view:{b.bot_id}")]
        )
    buttons.append(
        [
            InlineKeyboardButton(text="➕ 添加新机器人", callback_data="adm:bot:add"),
            InlineKeyboardButton(text="🔙 返回控制台", callback_data="adm:root"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def _build_bot_detail_keyboard(
    bot_id: int, is_active: bool, is_default: bool
) -> InlineKeyboardMarkup:
    """构建机器人详情操作键盘。"""
    rows = []
    if not is_default:
        toggle_text = "🔴 停用机器人" if is_active else "🟢 启用机器人"
        rows.append(
            [InlineKeyboardButton(text=toggle_text, callback_data=f"adm:bot:toggle:{bot_id}")]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔒 主控默认机器人（受保护）", callback_data=f"adm:bot:view:{bot_id}"
                )
            ]
        )
    if not is_default and is_active:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⭐ 设为主控默认", callback_data=f"adm:bot:setdefault:{bot_id}"
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="🔙 返回机器人列表", callback_data="adm:bots")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_assign_bot_keyboard(
    chat_id: int, bots: list, current_bot_id: int | None
) -> InlineKeyboardMarkup:
    """构建群组负责机器人切换键盘。"""
    buttons = []
    for b in bots:
        is_current = b.bot_id == current_bot_id
        check_mark = "✅ " if is_current else ""
        btn_text = f"{check_mark}@{b.username} ({b.display_name})"
        buttons.append(
            [
                InlineKeyboardButton(
                    text=btn_text, callback_data=f"adm:cbot_set:{chat_id}:{b.bot_id}"
                )
            ]
        )
    buttons.append(
        [InlineKeyboardButton(text="🔙 返回基础设置", callback_data=f"adm:basic:{chat_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=buttons)
